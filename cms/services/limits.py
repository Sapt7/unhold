"""Limit management.

Ten parameters, four hold buckets:

| Parameter | Stored | Meaning |
|---|---|---|
| Total | yes | sanctioned limit |
| Used | yes | amount that has become a receivable |
| Cash Used | yes | of which cash advance |
| Cash Total | yes | cash sub-limit, never above Total |
| Open To Buy | derived | Total - Used - holds |
| Cash Open To Buy | derived | cash total - cash used - cash hold, capped by OTB |
| Authorisation Hold | yes | authorised, not yet settled |
| Dispute Hold | yes | disputed, unpaid |
| Surplus Hold | yes | disputed, already paid |
| Surplus | yes | credit balance held for the customer |

The four transitions that matter:

* **Authorise** - hold up, OTB down. Used does not move; nothing is owed yet.
* **Settle** - hold down, Used up. The money becomes a receivable.
* **Reverse** - hold down, OTB back up.
* **EMI conversion** - Used down, EMI hold up, so the ring-fenced amount cannot be
  spent again until it is billed back through installments.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import Conflict, IllegalState, NotFound
from cms.core.ids import new
from cms.models import AccountLimits, AccountLimitAudit, LimitHold

CASH = "CASH"
OVERALL = "OVERALL"


class LimitsService:
    def __init__(self, session: Session):
        self.session = session

    # -- reads -------------------------------------------------------------
    def get(self, account_id: str) -> AccountLimits:
        row = self.session.scalar(
            select(AccountLimits).where(AccountLimits.account_id == account_id))
        if not row:
            raise NotFound("account limits not initialised",
                           details={"account_id": account_id})
        return row

    def snapshot(self, account_id: str) -> dict:
        row = self.get(account_id)
        return {
            "account_id": account_id,
            "total_paise": row.account_allocated_limit,
            "used_paise": row.account_used_limit,
            "cash_used_paise": row.account_used_cash_limit,
            "cash_total_paise": row.account_allocated_cash_limit,
            "open_to_buy_paise": row.open_to_buy,
            "cash_open_to_buy_paise": row.cash_open_to_buy,
            "authorisation_hold_paise": row.account_hold_authorisation,
            "cash_authorisation_hold_paise": row.account_hold_cash,
            "dispute_hold_paise": row.account_hold_dispute,
            "surplus_hold_paise": row.account_hold_surplus,
            "emi_hold_paise": row.account_hold_emi,
            "surplus_paise": row.account_surplus,
            "total_holds_paise": row.total_holds,
            # compatibility aliases used by earlier clients
            "account_allocated_limit_paise": row.account_allocated_limit,
            "account_used_limit_paise": row.account_used_limit,
            "account_hold_limit_paise": row.account_hold_authorisation,
            "account_available_limit_paise": row.open_to_buy,
            "account_allocated_cash_limit_paise": row.account_allocated_cash_limit,
            "account_used_cash_limit_paise": row.account_used_cash_limit,
            "account_available_cash_limit_paise": row.cash_open_to_buy,
            "account_used_emi_retail_limit_paise": row.account_hold_emi,
            "account_used_charge_limit_paise": 0,
            "account_used_overlimit_paise": max(
                0, row.account_used_limit - row.account_allocated_limit),
            "account_surplus_paise": row.account_surplus,
        }

    # -- initialisation ----------------------------------------------------
    def open(self, account_id: str, allocated: int, cash: int = 0) -> AccountLimits:
        if cash > allocated:
            raise Conflict("cash sub-limit cannot exceed the total limit",
                           code="CASH_LIMIT_ABOVE_OVERALL",
                           details={"cash_paise": cash, "total_paise": allocated})
        row = AccountLimits(account_limit_id=new("limit"), account_id=account_id,
                            account_allocated_limit=allocated,
                            account_allocated_cash_limit=cash)
        self.session.add(row)
        self.session.flush()
        return row

    # -- authorisation -----------------------------------------------------
    def authorise(self, account_id: str, amount_paise: int, *,
                  authorisation_id: str | None = None,
                  bucket: str = OVERALL, ttl_minutes: int = 30) -> LimitHold:
        if amount_paise <= 0:
            raise Conflict("authorisation amount must be positive",
                           code="INVALID_AMOUNT")
        row = self.get(account_id)

        if amount_paise > row.open_to_buy:
            raise Conflict("insufficient open to buy", code="LIMIT_EXCEEDED",
                           details={"open_to_buy_paise": row.open_to_buy,
                                    "requested_paise": amount_paise})
        if bucket == CASH and amount_paise > row.cash_open_to_buy:
            raise Conflict("insufficient cash open to buy",
                           code="CASH_LIMIT_EXCEEDED",
                           details={"cash_open_to_buy_paise": row.cash_open_to_buy,
                                    "requested_paise": amount_paise})

        row.account_hold_authorisation += amount_paise
        if bucket == CASH:
            row.account_hold_cash += amount_paise

        hold = LimitHold(hold_id=new("limit"), account_id=account_id,
                         authorisation_id=authorisation_id,
                         hold_kind="AUTHORISATION", bucket=bucket,
                         amount_paise=amount_paise, status="ACTIVE",
                         expires_at=datetime.now(timezone.utc)
                         + timedelta(minutes=ttl_minutes))
        self.session.add(hold)
        self.session.flush()
        return hold

    def release(self, hold_id: str, *, status: str = "RELEASED") -> LimitHold:
        """Release a hold without consuming it (reversal, expiry)."""
        hold = self.session.get(LimitHold, hold_id)
        if not hold:
            raise NotFound("hold not found", details={"hold_id": hold_id})
        if hold.status != "ACTIVE":
            return hold
        row = self.get(hold.account_id)
        self._remove_hold(row, hold.hold_kind, hold.bucket, hold.amount_paise)
        hold.status = status
        self.session.flush()
        return hold

    def _remove_hold(self, row: AccountLimits, kind: str, bucket: str,
                     amount: int) -> None:
        if kind == "AUTHORISATION":
            row.account_hold_authorisation = max(
                0, row.account_hold_authorisation - amount)
            if bucket == CASH:
                row.account_hold_cash = max(0, row.account_hold_cash - amount)
        elif kind == "DISPUTE":
            row.account_hold_dispute = max(0, row.account_hold_dispute - amount)
        elif kind == "SURPLUS":
            row.account_hold_surplus = max(0, row.account_hold_surplus - amount)
        elif kind == "EMI":
            row.account_hold_emi = max(0, row.account_hold_emi - amount)

    # -- settlement --------------------------------------------------------
    def settle(self, account_id: str, amount_paise: int, *,
               bucket: str = OVERALL) -> AccountLimits:
        """Convert a hold into used: the money is now a receivable."""
        row = self.get(account_id)
        row.account_hold_authorisation = max(
            0, row.account_hold_authorisation - amount_paise)
        if bucket == CASH:
            row.account_hold_cash = max(0, row.account_hold_cash - amount_paise)
        row.account_used_limit += amount_paise
        if bucket == CASH:
            row.account_used_cash_limit += amount_paise
        self.session.flush()
        return row

    def settle_hold(self, hold_id: str) -> AccountLimits:
        """Settlement: the hold comes down and the amount becomes used."""
        hold = self.session.get(LimitHold, hold_id)
        if not hold:
            raise NotFound("hold not found", details={"hold_id": hold_id})
        if hold.status != "ACTIVE":
            raise Conflict("hold is not active", code="HOLD_NOT_ACTIVE",
                           details={"status": hold.status})
        row = self.get(hold.account_id)
        self._remove_hold(row, "AUTHORISATION", hold.bucket, hold.amount_paise)
        row.account_used_limit += hold.amount_paise
        if hold.bucket == CASH:
            row.account_used_cash_limit += hold.amount_paise
        hold.status = "CONSUMED"
        self.session.flush()
        return row

    # -- fees and charges --------------------------------------------------
    def consume(self, account_id: str, amount_paise: int, *,
                bucket: str = OVERALL, allow_overlimit: bool = False) -> None:
        """Charge straight to used, bypassing a hold (fees, interest, clearing variance)."""
        if amount_paise <= 0:
            return
        row = self.get(account_id)
        if not allow_overlimit and amount_paise > row.open_to_buy:
            raise Conflict("insufficient open to buy for the charge",
                           code="LIMIT_EXCEEDED",
                           details={"open_to_buy_paise": row.open_to_buy,
                                    "requested_paise": amount_paise})
        row.account_used_limit += amount_paise
        if bucket == CASH:
            row.account_used_cash_limit += amount_paise
        self.session.flush()

    def sync_surplus(self, account_id: str, surplus_paise: int) -> None:
        row = self.get(account_id)
        row.account_surplus = max(0, surplus_paise)
        self.session.flush()

    def release_used(self, account_id: str, amount_paise: int, *,
                     bucket: str = OVERALL) -> int:
        """A repayment reduces used. Anything beyond used is not a limit concept."""
        row = self.get(account_id)
        applied = min(row.account_used_limit, max(0, amount_paise))
        row.account_used_limit -= applied
        if bucket == CASH:
            row.account_used_cash_limit = max(0, row.account_used_cash_limit - applied)
        self.session.flush()
        return applied

    # -- EMI ---------------------------------------------------------------
    def convert_to_emi(self, account_id: str, amount_paise: int) -> AccountLimits:
        """Used comes down, the EMI hold goes up: the principal is ring-fenced."""
        row = self.get(account_id)
        if amount_paise > row.account_used_limit:
            raise Conflict("conversion exceeds the used limit",
                           code="EMI_CONVERSION_EXCEEDS_USED",
                           details={"used_paise": row.account_used_limit,
                                    "requested_paise": amount_paise})
        row.account_used_limit -= amount_paise
        row.account_hold_emi += amount_paise
        self.session.add(LimitHold(hold_id=new("limit"), account_id=account_id,
                                   hold_kind="EMI", bucket=OVERALL,
                                   amount_paise=amount_paise, status="ACTIVE"))
        self.session.flush()
        return row

    def release_emi_hold(self, account_id: str, amount_paise: int) -> AccountLimits:
        """Release EMI hold without converting to used (e.g., loan cancellation)."""
        row = self.get(account_id)
        relief = min(row.account_hold_emi, max(0, amount_paise))
        row.account_hold_emi -= relief
        self._consume_active_holds(account_id, "EMI", relief)
        self.session.flush()
        return row

    def _consume_active_holds(self, account_id: str, hold_kind: str,
                              amount_paise: int) -> None:
        remaining = amount_paise
        if remaining <= 0:
            return
        holds = list(self.session.scalars(
            select(LimitHold).where(
                LimitHold.account_id == account_id,
                LimitHold.hold_kind == hold_kind,
                LimitHold.status == "ACTIVE").order_by(LimitHold.created_at)))
        for h in holds:
            if remaining <= 0:
                break
            if h.amount_paise <= remaining:
                remaining -= h.amount_paise
                h.status = "RELEASED"
            else:
                h.amount_paise -= remaining
                remaining = 0

    def post_emi(self, account_id: str, amount_paise: int) -> AccountLimits:
        """An installment leaves the EMI hold and becomes used."""
        row = self.get(account_id)
        relief = min(row.account_hold_emi, amount_paise)
        row.account_hold_emi -= relief
        row.account_used_limit += relief
        self._consume_active_holds(account_id, "EMI", relief)
        self.session.flush()
        return row

    # -- disputes ----------------------------------------------------------
    def raise_dispute(self, account_id: str, amount_paise: int, *,
                      paid: bool, dispute_id: str | None = None) -> AccountLimits:
        """Hold the disputed amount: Surplus Hold if already paid, else Dispute."""
        row = self.get(account_id)
        if paid:
            row.account_hold_surplus += amount_paise
            kind = "SURPLUS"
        else:
            row.account_hold_dispute += amount_paise
            kind = "DISPUTE"
        self.session.add(LimitHold(hold_id=new("limit"), account_id=account_id,
                                   authorisation_id=dispute_id,
                                   hold_kind=kind, bucket=OVERALL,
                                   amount_paise=amount_paise, status="ACTIVE"))
        self.session.flush()
        return row

    def provisional_credit(self, account_id: str, amount_paise: int, *,
                           paid: bool) -> AccountLimits:
        """Temporary credit: the corresponding hold comes down without double-releasing used."""
        row = self.get(account_id)
        if paid:
            relief = min(row.account_hold_surplus, amount_paise)
            row.account_hold_surplus -= relief
            row.account_surplus += relief
            self._consume_active_holds(account_id, "SURPLUS", relief)
        else:
            relief = min(row.account_hold_dispute, amount_paise)
            row.account_hold_dispute -= relief
            self._consume_active_holds(account_id, "DISPUTE", relief)
        self.session.flush()
        return row

    def resolve_dispute(self, account_id: str, amount_paise: int, *,
                        paid: bool, merchant_liable: bool) -> dict:
        """Resolution branches."""
        row = self.get(account_id)
        before_otb = row.open_to_buy
        if merchant_liable:
            if paid:
                relief = min(row.account_hold_surplus, amount_paise)
                row.account_hold_surplus -= relief
                row.account_surplus += relief
                self._consume_active_holds(account_id, "SURPLUS", relief)
                branch = "MERCHANT_LIABLE_PAID"
            else:
                relief = min(row.account_hold_dispute, amount_paise)
                row.account_hold_dispute -= relief
                self._consume_active_holds(account_id, "DISPUTE", relief)
                branch = "MERCHANT_LIABLE_UNPAID"
        elif paid:
            relief = min(row.account_hold_surplus, amount_paise)
            row.account_hold_surplus -= relief
            self._consume_active_holds(account_id, "SURPLUS", relief)
            # If provisional credit already moved hold -> surplus, deduct from surplus
            from_surplus = max(0, amount_paise - relief)
            if from_surplus:
                row.account_surplus = max(0, row.account_surplus - from_surplus)
            branch = "SURPLUS_HOLD_RELEASED"
        else:
            relief = min(row.account_hold_dispute, amount_paise)
            row.account_hold_dispute -= relief
            self._consume_active_holds(account_id, "DISPUTE", relief)
            # Customer owes the full amount_paise even if provisional credit already released the hold
            row.account_used_limit += amount_paise
            branch = "CUSTOMER_LIABLE"
        self.session.flush()
        return {"branch": branch, "amount_paise": amount_paise if not merchant_liable else relief,
                "open_to_buy_before_paise": before_otb,
                "open_to_buy_after_paise": row.open_to_buy}

    # -- allocation --------------------------------------------------------
    def adjust(self, account_id: str, *, new_allocated: int | None = None,
               new_cash: int | None = None, reason: str,
               actor: str) -> AccountLimits:
        from cms.models import Account
        from cms.services.blockcodes import BlockCodeService

        account = self.session.get(Account, account_id)
        if account and (account.account_status != "ACTIVE"
                        or account.account_lifecycle in ("CLOSED", "WRITE_OFF")):
            raise Conflict("cannot adjust limits on a closed or written-off account",
                           code="ACCOUNT_NOT_ACTIVE",
                           details={"account_status": account.account_status,
                                    "account_lifecycle": account.account_lifecycle})
        row = self.get(account_id)
        old_alloc, old_avail = row.account_allocated_limit, row.open_to_buy
        old_used, old_hold = row.account_used_limit, row.account_hold_authorisation

        if new_allocated is not None:
            if new_allocated <= 0:
                raise Conflict("total limit must be positive", code="INVALID_LIMIT")
            if new_allocated > old_alloc:
                check = BlockCodeService(self.session).check_action(
                    account_id, "CREDIT_LIMIT_INCREASE")
                if not check["allowed"]:
                    raise Conflict("credit limit increase blocked by " + str(check.get("denied_by")),
                                   code="LIMIT_INCREASE_BLOCKED", details=check)
            if new_allocated < row.account_used_limit + row.total_holds:
                raise Conflict("total limit cannot fall below used plus holds",
                               code="LIMIT_BELOW_UTILISATION",
                               details={"used_paise": row.account_used_limit,
                                        "hold_paise": row.total_holds,
                                        "requested_paise": new_allocated})
            row.account_allocated_limit = new_allocated
            if row.account_allocated_cash_limit > new_allocated:
                row.account_allocated_cash_limit = new_allocated
        if new_cash is not None:
            if new_cash < 0:
                raise Conflict("cash limit cannot be negative", code="INVALID_LIMIT")
            if new_cash > row.account_allocated_limit:
                raise Conflict("cash sub-limit cannot exceed the total limit",
                               code="CASH_LIMIT_ABOVE_OVERALL")
            if new_cash < row.account_used_cash_limit + row.account_hold_cash:
                raise Conflict("cash limit cannot fall below cash used plus holds",
                               code="CASH_LIMIT_BELOW_UTILISATION")
            row.account_allocated_cash_limit = new_cash

        self.session.add(AccountLimitAudit(
            account_limit_audit_id=new("limit_audit"), account_id=account_id,
            account_new_allocated_limit=row.account_allocated_limit,
            account_old_allocated_limit=old_alloc,
            account_new_available_limit=row.open_to_buy,
            account_old_available_limit=old_avail,
            account_new_hold_limit=row.account_hold_authorisation,
            account_old_hold_limit=old_hold,
            account_new_used_limit=row.account_used_limit,
            account_old_used_limit=old_used,
            change_reason=reason, changed_by=actor))
        self.session.flush()
        return row

    # -- guards ------------------------------------------------------------
    def assert_not_over_limit(self, account_id: str) -> None:
        row = self.get(account_id)
        if min(row.account_used_limit, row.account_hold_authorisation,
               row.account_hold_dispute, row.account_hold_surplus,
               row.account_hold_emi) < 0:
            raise IllegalState("limit accounting produced a negative balance",
                               details={"account_id": account_id})
