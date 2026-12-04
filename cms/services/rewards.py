"""Rewards.

A program opts in with a ``REWARDS`` policy. Without one, an account earns nothing
and redemption is refused - same rule as every other program behaviour.

* **Earning** is non-financial: a settled purchase adds points to the account's
  points ledger; a refund takes back the points it earned, pro rata.
* **Redemption** converts points to a statement credit. That *is* money, so it is
  a balanced voucher: the bank's rewards funding arrives through bank clearing into
  the customer's credit balance, and is then apportioned exactly like a repayment.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cms.core.errors import Conflict, NotFound, PolicyDenied, ValidationFailed
from cms.core.ids import new
from cms.domain.enums import LedgerCode, LedgerEvent
from cms.models import Account, Authorisation, Policy, RewardEntry, Settlement

POLICY_CODE = "REWARDS"


def validate_rewards_rules(rules: dict[str, Any]) -> None:
    earn = rules.get("earn_points_per_100_inr")
    rate = rules.get("redemption_paise_per_point")
    if not isinstance(earn, (int, float)) or earn < 0:
        raise ValidationFailed("earn_points_per_100_inr must be a non-negative number",
                               code="BAD_POLICY_RULE")
    if not isinstance(rate, int) or rate <= 0:
        raise ValidationFailed("redemption_paise_per_point must be a positive integer",
                               code="BAD_POLICY_RULE")
    if int(rules.get("min_redemption_points", 0)) < 0:
        raise ValidationFailed("min_redemption_points cannot be negative",
                               code="BAD_POLICY_RULE")


class RewardService:
    def __init__(self, session: Session):
        self.session = session

    def policy(self, program_id: str) -> Policy | None:
        from cms.services.policy import PolicyEngine

        return PolicyEngine(self.session).optional(program_id, POLICY_CODE)

    def balance(self, account_id: str) -> int:
        return int(self.session.scalar(
            select(func.coalesce(func.sum(RewardEntry.points), 0)).where(
                RewardEntry.account_id == account_id)) or 0)

    # ---- earning -------------------------------------------------------------
    def earn_for_settlement(self, settlement: Settlement) -> RewardEntry | None:
        account = self.session.get(Account, settlement.account_id)
        pol = self.policy(account.program_id) if account else None
        if not pol or settlement.settlement_type != "PURCHASE":
            return None
        rules = pol.rules or {}
        auth = self.session.get(Authorisation, settlement.authorisation_id)
        channel = auth.transaction_channel if auth else None
        if channel and channel in (rules.get("excluded_channels") or []):
            return None
        rate = float(rules.get("earn_points_per_100_inr") or 0)
        points = int((settlement.settled_amount_paise // 10_000) * rate)
        if points <= 0:
            return None
        entry = RewardEntry(
            reward_entry_id=new("reward"), account_id=settlement.account_id,
            entry_type="EARN", points=points, source_type="SETTLEMENT",
            source_id=settlement.settlement_id,
            spend_paise=settlement.settled_amount_paise,
            narrative=(auth.merchant_name if auth and auth.merchant_name else "Purchase"),
            policy_id=pol.policy_id)
        self.session.add(entry)
        self.session.flush()
        return entry

    def reverse_for_refund(self, original: Settlement, refund_amount_paise: int) -> RewardEntry | None:
        earned = self.session.scalar(select(RewardEntry).where(
            RewardEntry.source_id == original.settlement_id,
            RewardEntry.entry_type == "EARN"))
        if not earned or not original.settled_amount_paise:
            return None
        points = (earned.points * refund_amount_paise) // original.settled_amount_paise
        already = -int(self.session.scalar(
            select(func.coalesce(func.sum(RewardEntry.points), 0)).where(
                RewardEntry.source_id == original.settlement_id,
                RewardEntry.entry_type == "REVERSAL")) or 0)
        points = min(points, earned.points - already)
        if points <= 0:
            return None
        entry = RewardEntry(
            reward_entry_id=new("reward"), account_id=original.account_id,
            entry_type="REVERSAL", points=-points, source_type="REFUND",
            source_id=original.settlement_id, spend_paise=-refund_amount_paise,
            narrative="Points reversed on refund", policy_id=earned.policy_id)
        self.session.add(entry)
        self.session.flush()
        return entry

    # ---- redemption ----------------------------------------------------------
    def redeem(self, account_id: str, *, points: int, actor: str,
               operation_id: str | None = None) -> dict[str, Any]:
        from cms.services.billing import BillingService
        from cms.services.ledger import Line, LedgerService

        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        pol = self.policy(account.program_id)
        if not pol:
            raise PolicyDenied("this program has no rewards policy",
                               code="REWARDS_NOT_OFFERED")
        if account.account_status not in ("ACTIVE",):
            raise Conflict("rewards can only be redeemed on an active account",
                           code="ACCOUNT_NOT_ACTIVE",
                           details={"account_status": account.account_status})
        rules = pol.rules or {}
        minimum = int(rules.get("min_redemption_points", 0))
        available = self.balance(account_id)
        if points <= 0:
            raise ValidationFailed("points must be positive", code="BAD_POINTS")
        if points < minimum:
            raise Conflict(f"minimum redemption is {minimum} points",
                           code="BELOW_MIN_REDEMPTION",
                           details={"min_redemption_points": minimum})
        if points > available:
            raise Conflict("not enough points", code="INSUFFICIENT_POINTS",
                           details={"available_points": available, "requested": points})
        value = points * int(rules["redemption_paise_per_point"])
        voucher = LedgerService(self.session).post_voucher(
            account=account, event_type=LedgerEvent.ADJUSTMENT.value,
            lines=[Line(LedgerCode.BANK_CLEARING.value, "D", value, component="REWARD"),
                   Line(LedgerCode.REPAYMENT.value, "C", value, component="REWARD")],
            narrative=f"rewards redemption: {points} points",
            source_type="REWARD", source_id=None, operation_id=operation_id)
        allocation = BillingService(self.session).allocate(
            account, value, repayment_voucher_id=voucher.voucher_id,
            operation_id=operation_id)
        entry = RewardEntry(
            reward_entry_id=new("reward"), account_id=account_id, entry_type="REDEEM",
            points=-points, source_type="STATEMENT_CREDIT", cash_value_paise=value,
            voucher_id=voucher.voucher_id, narrative="Redeemed as statement credit",
            actor=actor, policy_id=pol.policy_id)
        self.session.add(entry)
        self.session.flush()
        return {"reward_entry_id": entry.reward_entry_id, "points": points,
                "cash_value_paise": value, "voucher_id": voucher.voucher_id,
                "allocated_paise": allocation.get("allocated_paise", 0),
                "surplus_paise": allocation.get("surplus_paise", 0),
                "points_balance": self.balance(account_id)}

    # ---- read ----------------------------------------------------------------
    def summary(self, account_id: str) -> dict[str, Any]:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        pol = self.policy(account.program_id)
        rows = list(self.session.scalars(
            select(RewardEntry).where(RewardEntry.account_id == account_id)
            .order_by(RewardEntry.created_at.desc())))
        balance = sum(r.points for r in rows)
        rules = (pol.rules or {}) if pol else {}
        rate = int(rules.get("redemption_paise_per_point") or 0)
        return {
            "offered": bool(pol),
            "policy": ({"policy_id": pol.policy_id, "version": pol.policy_version,
                        "rules": rules} if pol else None),
            "points_balance": balance,
            "cash_value_paise": balance * rate,
            "earned_points": sum(r.points for r in rows if r.entry_type == "EARN"),
            "redeemed_points": -sum(r.points for r in rows if r.entry_type == "REDEEM"),
            "reversed_points": -sum(r.points for r in rows if r.entry_type == "REVERSAL"),
            "min_redemption_points": int(rules.get("min_redemption_points", 0)),
            "entries": [{"reward_entry_id": r.reward_entry_id, "entry_type": r.entry_type,
                         "points": r.points, "source_type": r.source_type,
                         "source_id": r.source_id, "spend_paise": r.spend_paise,
                         "cash_value_paise": r.cash_value_paise, "voucher_id": r.voucher_id,
                         "narrative": r.narrative, "actor": r.actor,
                         "created_at": r.created_at.isoformat()} for r in rows],
        }
