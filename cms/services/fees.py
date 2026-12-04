"""Fees and charges, driven entirely by program-level fee policies.

A fee policy *is* the fee definition: type, computation method, value, cap, floor
and GST rate. There is no separate fee catalogue, so a program cannot have a fee
that no policy describes, and two programs cannot silently share one definition.

GST is split at posting time: intra-state supply produces CGST + SGST (the odd
paise goes to SGST so the halves always sum exactly), inter-state produces IGST.
Every fee and every EMI interest charge carries its tax on the same voucher as the
income it taxes.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import Conflict, NotFound
from cms.core.ids import new
from cms.core.money import bp
from cms.domain import fees as fee_registry
from cms.domain.chart import LedgerCode
from cms.domain.enums import GstMode, LedgerEvent, PolicyCategory
from cms.models import Account, Client, FeeCharge, Policy, Program
from cms.services.ledger import LedgerService, Line
from cms.services.limits import LimitsService
from cms.services.policy import PolicyEngine


def split_gst(total_gst_paise: int, mode: str) -> dict[str, int]:
    """Split GST into its components. Intra-state halves always sum exactly."""
    if mode == GstMode.INTER.value:
        return {"CGST": 0, "SGST": 0, "IGST": total_gst_paise}
    cgst = total_gst_paise // 2
    return {"CGST": cgst, "SGST": total_gst_paise - cgst, "IGST": 0}


class FeeService:
    def __init__(self, session: Session):
        self.session = session
        self.ledger = LedgerService(session)
        self.limits = LimitsService(session)
        self.policies = PolicyEngine(session)

    # -- policy-backed definitions ----------------------------------------
    def fee_policy(self, program_id: str, fee_code: str) -> Policy:
        return self.policies.fee_policy(program_id, fee_code)

    def available_fees(self, program_id: str) -> list[Policy]:
        return self.policies.with_category(program_id, PolicyCategory.FEE.value)

    def compute(self, policy: Policy, base_amount_paise: int) -> int:
        rules = policy.rules
        method = rules["fee_method"]
        if method == "FLAT":
            amount = int(rules.get("flat_amount_paise", 0))
        elif method == "PERCENTAGE":
            amount = bp(base_amount_paise, int(rules.get("percentage_bp", 0)))
        elif method == "SLAB":
            amount = self._slab(rules.get("slabs") or [], base_amount_paise)
        else:  # pragma: no cover - blocked by policy validation
            raise Conflict(f"unsupported fee method {method!r}", code="BAD_FEE_METHOD")

        if rules.get("floor_paise") is not None:
            amount = max(amount, int(rules["floor_paise"]))
        if rules.get("cap_paise") is not None:
            amount = min(amount, int(rules["cap_paise"]))
        return amount

    @staticmethod
    def _slab(slabs: list[dict[str, Any]], base_paise: int) -> int:
        for slab in slabs:
            upto = slab.get("upto_paise")
            if upto is None or base_paise <= int(upto):
                if "amount_paise" in slab:
                    return int(slab["amount_paise"])
                return bp(base_paise, int(slab.get("percentage_bp", 0)))
        return 0

    def gst_rate_bp(self, policy: Policy, program) -> int:
        return int(policy.rules.get("gst_bp", program.gst_bp))

    # -- posting -----------------------------------------------------------
    def charge(self, account_id: str, *, fee_code: str,
               base_amount_paise: int = 0, reference: str | None = None,
               operation_id: str | None = None,
               narrative: str | None = None) -> FeeCharge:
        """Compute the fee from its policy, then post it."""
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        policy = self.fee_policy(account.program_id, fee_code)
        amount = self.compute(policy, base_amount_paise)
        if amount <= 0:
            raise Conflict("computed fee is zero; check the fee policy",
                           code="ZERO_FEE", details={"fee_code": fee_code})
        return self.post_amount(account, policy=policy, fee_amount_paise=amount,
                                base_amount_paise=base_amount_paise,
                                reference=reference, operation_id=operation_id,
                                narrative=narrative)

    def charge_amount(self, account_id: str, *, fee_code: str,
                      fee_amount_paise: int, base_amount_paise: int = 0,
                      reference: str | None = None,
                      operation_id: str | None = None,
                      narrative: str | None = None) -> FeeCharge:
        """Post a fee whose amount was computed elsewhere.

        The batch uses this: finance charges and late payment charges are accrued
        daily and then liquidated at an exact amount, which must not be
        recomputed from today's balance.
        """
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        policy = self.fee_policy(account.program_id, fee_code)
        if fee_amount_paise <= 0:
            raise Conflict("fee amount must be positive", code="ZERO_FEE")
        return self.post_amount(account, policy=policy,
                                fee_amount_paise=fee_amount_paise,
                                base_amount_paise=base_amount_paise,
                                reference=reference, operation_id=operation_id,
                                narrative=narrative)

    def post_amount(self, account: Account, *, policy: Policy, fee_amount_paise: int,
                    base_amount_paise: int = 0, reference: str | None = None,
                    operation_id: str | None = None,
                    narrative: str | None = None) -> FeeCharge:
        program = self.session.get(Program, account.program_id)
        client = self.session.get(Client, account.client_id)
        rules = policy.rules
        fee_type = fee_registry.definition(rules["fee_type"])
        fee_class = rules.get("fee_class", fee_type.fee_class.value)

        gst_total = bp(fee_amount_paise, self.gst_rate_bp(policy, program))
        components = split_gst(gst_total, client.gst_mode)
        total = fee_amount_paise + gst_total

        # Post to dedicated FEE_RECEIVABLE / CHARGE_RECEIVABLE and GST_RECEIVABLE
        # ledgers so PRINCIPAL holds purchases only.
        recv_code = (LedgerCode.FEE_RECEIVABLE.value if fee_class == "FEE"
                     else LedgerCode.CHARGE_RECEIVABLE.value)
        income_code = (LedgerCode.FEE.value if fee_class == "FEE"
                       else LedgerCode.CHARGE.value)
        fee_label = fee_type.label
        lines = [
            Line(recv_code, "D", fee_amount_paise, component=fee_class,
                 narrative=fee_label),
            Line(income_code, "C", fee_amount_paise, component=fee_class,
                 narrative=fee_label),
        ]
        if components["CGST"]:
            lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "D", components["CGST"],
                              component="TAX", narrative=f"CGST on {fee_label}"))
            lines.append(Line(LedgerCode.GST_CGST.value, "C", components["CGST"],
                              component="TAX", narrative=f"CGST on {fee_label}"))
        if components["SGST"]:
            lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "D", components["SGST"],
                              component="TAX", narrative=f"SGST on {fee_label}"))
            lines.append(Line(LedgerCode.GST_SGST.value, "C", components["SGST"],
                              component="TAX", narrative=f"SGST on {fee_label}"))
        if components["IGST"]:
            lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "D", components["IGST"],
                              component="TAX", narrative=f"IGST on {fee_label}"))
            lines.append(Line(LedgerCode.GST_IGST.value, "C", components["IGST"],
                              component="TAX", narrative=f"IGST on {fee_label}"))

        charge = FeeCharge(
            fee_charge_id=new("fee_charge"), account_id=account.account_id,
            policy_id=policy.policy_id, policy_code=policy.policy_code,
            fee_type=rules["fee_type"], fee_class=fee_class,
            base_amount_paise=base_amount_paise, fee_amount_paise=fee_amount_paise,
            gst_paise=gst_total, cgst_paise=components["CGST"],
            sgst_paise=components["SGST"], igst_paise=components["IGST"],
            total_amount_paise=total, status="POSTED", reference=reference)
        self.session.add(charge)
        self.session.flush()

        voucher = self.ledger.post_voucher(
            account=account,
            event_type=(LedgerEvent.FEE_CHARGE.value if fee_class == "FEE"
                        else LedgerEvent.CHARGE_POSTING.value),
            lines=lines,
            narrative=narrative or f"{policy.policy_name} ({policy.policy_code})",
            source_type="FEE_CHARGE", source_id=charge.fee_charge_id,
            operation_id=operation_id)

        charge.voucher_id = voucher.voucher_id

        # Rule: policy decides whether the fee, the charge and its GST touch the
        # limit. Each part is judged separately, so a program can exclude the tax
        # while still charging the fee against Open To Buy.
        from cms.services import inclusion

        key = "charges" if fee_class == "CHARGE" else "fees"
        consumes = 0
        if inclusion.includes(self.session, account.program_id, key):
            consumes += fee_amount_paise
        if gst_total and inclusion.includes(self.session, account.program_id, "gst"):
            consumes += gst_total
        if consumes:
            self.limits.consume(account.account_id, consumes, allow_overlimit=True)
        self.session.flush()
        return charge

    def list(self, account_id: str, *, limit: int = 100) -> list[FeeCharge]:
        return list(self.session.scalars(
            select(FeeCharge).where(FeeCharge.account_id == account_id)
            .order_by(FeeCharge.created_at.desc()).limit(limit)))

    def get(self, fee_charge_id: str) -> FeeCharge:
        charge = self.session.get(FeeCharge, fee_charge_id)
        if not charge:
            raise NotFound("fee charge not found",
                           details={"fee_charge_id": fee_charge_id})
        return charge
