"""Waivers.

A waiver is a *logged, authorised reversal of income*, not a deletion. Three
waiver types exist - fee, charge, EMI interest - and each is permitted only if the
program carries the matching policy. No policy means no waiver: the CMS will not
fall back to a default, because a default waiver rule is a policy decision that
nobody made.

The posting is the mirror image of the original charge:

    debit  FEE / CHARGE / EMI_INTEREST   (income comes back down)
    debit  GST components                (tax comes back down)
    credit PRINCIPAL                     (customer owes less)

GST is waived in proportion to the amount waived, using the program's rate, so the
tax reversal always matches the income reversal.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cms.core import clock
from cms.core.errors import Conflict, IllegalState, NotFound, PolicyDenied
from cms.core.ids import new
from cms.core.money import bp, pct_of
from cms.domain.chart import LedgerCode
from cms.domain.enums import LedgerEvent, WaiverType
from cms.models import (Account, Client, FeeCharge, LedgerEntry, Program, Waiver)
from cms.services import inclusion
from cms.services.fees import split_gst
from cms.services.ledger import LedgerService, Line
from cms.services.limits import LimitsService
from cms.services.policy import PolicyEngine


class WaiverService:
    def __init__(self, session: Session):
        self.session = session
        self.ledger = LedgerService(session)
        self.limits = LimitsService(session)
        self.policies = PolicyEngine(session)

    # -- facts and policy gate --------------------------------------------
    def facts(self, account: Account, *, waiver_type: str, amount_paise: int,
              fee_type: str | None = None, fee_code: str | None = None,
              total_charge_paise: int | None = None) -> dict[str, Any]:
        prior_count = self.session.scalar(
            select(func.count(Waiver.waiver_id)).where(
                Waiver.account_id == account.account_id)) or 0
        prior_amount = self.session.scalar(
            select(func.coalesce(func.sum(Waiver.waived_amount_paise), 0)).where(
                Waiver.account_id == account.account_id)) or 0
        return {
            "waiver_type": waiver_type,
            "amount_paise": amount_paise,
            "fee_type": fee_type or "",
            "fee_code": fee_code or "",
            "total_charge_paise": total_charge_paise if total_charge_paise is not None
            else amount_paise,
            "prior_waiver_count": int(prior_count),
            "prior_waived_paise": int(prior_amount),
            "account_lifecycle": account.account_lifecycle,
            "account_age_days": (clock.today() - account.account_open_date).days,
        }

    def _require_policy(self, account: Account, waiver_type: str, facts: dict[str, Any]):
        policy = self.policies.waiver_policy(account.program_id, waiver_type)
        result = self.policies.evaluate(policy.rules.get("conditions", {}), facts)
        max_amount = policy.rules.get("max_amount_paise")
        if max_amount is not None and facts["amount_paise"] > int(max_amount):
            result.failures.append(
                f"$: amount_paise {facts['amount_paise']} exceeds policy cap "
                f"{max_amount}")
            result.passed = False
        if not result.passed:
            raise PolicyDenied(
                f"{waiver_type} waiver is not permitted by {policy.policy_code} "
                f"v{policy.policy_version}",
                details={"policy_code": policy.policy_code,
                         "policy_version": policy.policy_version,
                         "failures": result.failures})
        return policy

    def eligibility(self, account_id: str, *, waiver_type: str, amount_paise: int,
                    fee_type: str | None = None, fee_code: str | None = None,
                    total_charge_paise: int | None = None) -> dict[str, Any]:
        account = self._account(account_id)
        facts = self.facts(account, waiver_type=waiver_type, amount_paise=amount_paise,
                           fee_type=fee_type, fee_code=fee_code,
                           total_charge_paise=total_charge_paise)
        try:
            policy = self._require_policy(account, waiver_type, facts)
        except NotFound as exc:
            return {"eligible": False, "reason": "POLICY_MISSING",
                    "message": exc.message, "facts": facts}
        except PolicyDenied as exc:
            return {"eligible": False, "reason": "POLICY_DENIED",
                    "message": exc.message, "details": exc.details, "facts": facts}
        return {"eligible": True, "policy_code": policy.policy_code,
                "policy_version": policy.policy_version, "facts": facts}

    # -- fee / charge waiver ----------------------------------------------
    def waive_fee(self, fee_charge_id: str, *, amount_paise: int | None = None,
                  reason: str, approved_by: str, approval_ref: str | None = None,
                  operation_id: str | None = None) -> Waiver:
        charge = self.session.get(FeeCharge, fee_charge_id)
        if not charge:
            raise NotFound("fee charge not found",
                           details={"fee_charge_id": fee_charge_id})
        if charge.status == "WAIVED":
            raise Conflict("fee charge already fully waived", code="ALREADY_WAIVED")
        if charge.status not in ("POSTED", "PARTIALLY_WAIVED"):
            raise Conflict("only a posted charge can be waived",
                           code="CHARGE_NOT_POSTED")

        account = self._account(charge.account_id)
        remaining = charge.total_amount_paise - charge.waived_amount_paise
        amount = amount_paise if amount_paise is not None else remaining
        if amount <= 0 or amount > remaining:
            raise Conflict("waiver amount must be positive and within the charge",
                           code="INVALID_WAIVER_AMOUNT",
                           details={"remaining_paise": remaining,
                                    "requested_paise": amount})

        waiver_type = (WaiverType.CHARGE if charge.fee_class == "CHARGE"
                       else WaiverType.FEE)
        facts = self.facts(account, waiver_type=waiver_type.value, amount_paise=amount,
                           fee_type=charge.fee_type, fee_code=charge.policy_code,
                           total_charge_paise=charge.total_amount_paise)
        policy = self._require_policy(account, waiver_type.value, facts)

        # Split the waived amount between the fee and its tax, pro-rata half-up.
        gross = charge.fee_amount_paise + charge.gst_paise
        gst_share = pct_of(charge.gst_paise, amount, gross) if gross else 0
        fee_share = amount - gst_share
        client = self.session.get(Client, account.client_id)
        components = split_gst(gst_share, client.gst_mode)

        income_code = (LedgerCode.CHARGE.value if charge.fee_class == "CHARGE"
                       else LedgerCode.FEE.value)
        recv_code = (LedgerCode.CHARGE_RECEIVABLE.value if charge.fee_class == "CHARGE"
                     else LedgerCode.FEE_RECEIVABLE.value)
        lines = [Line(income_code, "D", fee_share, component=charge.fee_class),
                 Line(recv_code, "C", fee_share, component=charge.fee_class)]
        if components["CGST"]:
            lines.append(Line(LedgerCode.GST_CGST.value, "D", components["CGST"],
                              component="TAX"))
            lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "C", components["CGST"],
                              component="TAX"))
        if components["SGST"]:
            lines.append(Line(LedgerCode.GST_SGST.value, "D", components["SGST"],
                              component="TAX"))
            lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "C", components["SGST"],
                              component="TAX"))
        if components["IGST"]:
            lines.append(Line(LedgerCode.GST_IGST.value, "D", components["IGST"],
                              component="TAX"))
            lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "C", components["IGST"],
                              component="TAX"))

        waiver = Waiver(
            waiver_id=new("waiver"), account_id=charge.account_id,
            waiver_type=waiver_type.value, target_type="FEE_CHARGE",
            target_id=fee_charge_id, policy_id=policy.policy_id,
            policy_code=policy.policy_code, waived_amount_paise=fee_share,
            gst_paise=gst_share, waiver_reason=reason, approved_by=approved_by,
            approval_ref=approval_ref)
        self.session.add(waiver)
        self.session.flush()

        orig_bill_id = None
        if charge.voucher_id:
            orig_entry = self.session.scalar(
                select(LedgerEntry).where(
                    LedgerEntry.voucher_id == charge.voucher_id,
                    LedgerEntry.is_billed.is_(True),
                    LedgerEntry.bill_id.is_not(None)))
            if orig_entry:
                orig_bill_id = orig_entry.bill_id

        voucher = self.ledger.post_voucher(
            account=account, event_type=LedgerEvent.WAIVER.value, lines=lines,
            narrative=f"waiver of {charge.policy_code} by {approved_by}",
            source_type="WAIVER", source_id=waiver.waiver_id,
            operation_id=operation_id, bill_id=orig_bill_id)
        if orig_bill_id:
            self.ledger.set_billed(voucher.voucher_id, orig_bill_id)
        waiver.voucher_id = voucher.voucher_id

        charge.waived_amount_paise += amount
        charge.status = ("WAIVED" if charge.waived_amount_paise >= charge.total_amount_paise
                         else "PARTIALLY_WAIVED")
        key = "charges" if charge.fee_class == "CHARGE" else "fees"
        release = ((fee_share if inclusion.includes(self.session, account.program_id, key) else 0)
                   + (gst_share if inclusion.includes(self.session, account.program_id, "gst") else 0))
        if release > 0:
            self.limits.release_used(charge.account_id, release)
        self.ledger.move_excess_to_surplus(
            account=account, reason=f"waiver credit on {charge.policy_code}",
            operation_id=operation_id)
        self.session.flush()
        return waiver

    # -- EMI interest waiver ----------------------------------------------
    def waive_emi_interest(self, entry_id: str, *, amount_paise: int | None = None,
                           reason: str, approved_by: str,
                           approval_ref: str | None = None,
                           operation_id: str | None = None) -> Waiver:
        entry = self.session.get(LedgerEntry, entry_id)
        if not entry:
            raise NotFound("ledger entry not found", details={"entry_id": entry_id})
        is_income = (entry.ledger_code == LedgerCode.EMI_INTEREST.value and entry.entry_direction == "C")
        is_recv = (entry.ledger_code == LedgerCode.EMI_INTEREST_RECEIVABLE.value and entry.entry_direction == "D")
        if not (is_income or is_recv):
            raise IllegalState("entry is not a posted EMI interest charge",
                               details={"ledger_code": entry.ledger_code,
                                        "direction": entry.entry_direction})

        account = self._account(entry.account_id)
        prior = self.session.scalar(
            select(func.coalesce(func.sum(Waiver.waived_amount_paise), 0)).where(
                Waiver.account_id == account.account_id,
                Waiver.waiver_type == WaiverType.EMI_INTEREST.value,
                Waiver.target_id == entry_id))
        remaining = entry.transaction_amount_paise - int(prior or 0)
        amount = amount_paise if amount_paise is not None else remaining
        if amount <= 0 or amount > remaining:
            raise Conflict("waiver amount must be positive and within the interest",
                           code="INVALID_WAIVER_AMOUNT",
                           details={"remaining_paise": remaining,
                                    "requested_paise": amount})

        facts = self.facts(account, waiver_type=WaiverType.EMI_INTEREST.value,
                           amount_paise=amount)
        policy = self._require_policy(account, WaiverType.EMI_INTEREST.value, facts)

        program = self.session.get(Program, account.program_id)
        client = self.session.get(Client, account.client_id)
        gst = bp(amount, program.gst_bp)
        components = split_gst(gst, client.gst_mode)
        amount + gst

        lines = [Line(LedgerCode.EMI_INTEREST.value, "D", amount, component="INTEREST"),
                 Line(LedgerCode.EMI_INTEREST_RECEIVABLE.value, "C", amount, component="INTEREST")]
        if components["CGST"]:
            lines.append(Line(LedgerCode.GST_CGST.value, "D", components["CGST"],
                              component="TAX"))
            lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "C", components["CGST"],
                              component="TAX"))
        if components["SGST"]:
            lines.append(Line(LedgerCode.GST_SGST.value, "D", components["SGST"],
                              component="TAX"))
            lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "C", components["SGST"],
                              component="TAX"))
        if components["IGST"]:
            lines.append(Line(LedgerCode.GST_IGST.value, "D", components["IGST"],
                              component="TAX"))
            lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "C", components["IGST"],
                              component="TAX"))

        waiver = Waiver(
            waiver_id=new("waiver"), account_id=account.account_id,
            waiver_type=WaiverType.EMI_INTEREST.value, target_type="LEDGER_ENTRY",
            target_id=entry_id, policy_id=policy.policy_id,
            policy_code=policy.policy_code, waived_amount_paise=amount,
            gst_paise=gst, waiver_reason=reason, approved_by=approved_by,
            approval_ref=approval_ref)
        self.session.add(waiver)
        self.session.flush()

        orig_bill_id = entry.bill_id if entry.is_billed else None
        voucher = self.ledger.post_voucher(
            account=account, event_type=LedgerEvent.WAIVER.value, lines=lines,
            narrative=f"EMI interest waiver by {approved_by}",
            source_type="WAIVER", source_id=waiver.waiver_id,
            operation_id=operation_id, bill_id=orig_bill_id)
        if orig_bill_id:
            self.ledger.set_billed(voucher.voucher_id, orig_bill_id)
        waiver.voucher_id = voucher.voucher_id
        release = ((amount if inclusion.includes(self.session, account.program_id, "emi_interest") else 0)
                   + (gst if inclusion.includes(self.session, account.program_id, "gst") else 0))
        if release > 0:
            self.limits.release_used(account.account_id, release)
        self.ledger.move_excess_to_surplus(
            account=account, reason="EMI interest waiver credit",
            operation_id=operation_id)
        self.session.flush()
        return waiver

    # -- reads -------------------------------------------------------------
    def list(self, account_id: str, *, limit: int = 100) -> list[Waiver]:
        return list(self.session.scalars(
            select(Waiver).where(Waiver.account_id == account_id)
            .order_by(Waiver.created_at.desc()).limit(limit)))

    def _account(self, account_id: str) -> Account:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        return account
