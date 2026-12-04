from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from cms.api import serializers as s
from cms.api.deps import actor, db, idempotency_key, run_operation
from cms.core.errors import NotFound
from cms.models import FeeCharge, LedgerEntry
from cms.schemas import FeeChargeCreate, FeeWaiverCreate, InterestWaiverCreate
from cms.services.fees import FeeService
from cms.services.waivers import WaiverService

router = APIRouter(tags=["Fee and Charges Management", "Waivers"])


@router.get("/programs/{program_id}/fee-policies",
            summary="Fee policies a program can charge")
def program_fees(program_id: str, session: Session = Depends(db)):
    rows = FeeService(session).available_fees(program_id)
    return {"items": [{"policy_id": p.policy_id, "fee_code": p.policy_code,
                       "fee_name": p.policy_name, **p.rules} for p in rows],
            "count": len(rows)}


@router.post("/accounts/{account_id}/fees", status_code=201,
             summary="Charge a fee derived from its policy")
def charge_fee(account_id: str, payload: FeeChargeCreate, session: Session = Depends(db),
               actor_name: str = Depends(actor),
               key: str | None = Depends(idempotency_key)):
    def work(op):
        charge = FeeService(session).charge(
            account_id, fee_code=payload.fee_code,
            base_amount_paise=payload.base_amount_paise, reference=payload.reference,
            operation_id=op.operation_id, narrative=payload.narrative)
        return {"fee": s.fee(charge), "voucher_id": charge.voucher_id}

    return run_operation(session, operation_type="FEE_CHARGE", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)


@router.get("/accounts/{account_id}/fees", summary="Fee charges on the account")
def list_fees(account_id: str, session: Session = Depends(db)):
    charges = FeeService(session).list(account_id)
    return {"items": [s.fee(c) for c in charges], "count": len(charges)}


@router.get("/accounts/{account_id}/waivers", summary="Waiver log")
def list_waivers(account_id: str, session: Session = Depends(db)):
    rows = WaiverService(session).list(account_id)
    return {"items": [s.waiver(w) for w in rows], "count": len(rows)}


# ---- fee waiver -----------------------------------------------------------
@router.get("/fees/{fee_charge_id}/waiver-eligibility",
            summary="Would the program's waiver policy allow this?")
def fee_waiver_eligibility(fee_charge_id: str, amount_paise: int | None = None,
                           session: Session = Depends(db)):
    charge = session.get(FeeCharge, fee_charge_id)
    if not charge:
        raise NotFound("fee charge not found", details={"fee_charge_id": fee_charge_id})
    remaining = charge.total_amount_paise - charge.waived_amount_paise
    amount = amount_paise if amount_paise is not None else remaining
    waiver_type = "CHARGE" if charge.fee_class == "CHARGE" else "FEE"
    return WaiverService(session).eligibility(
        charge.account_id, waiver_type=waiver_type, amount_paise=amount,
        fee_type=charge.fee_type, fee_code=charge.policy_code,
        total_charge_paise=charge.total_amount_paise)


@router.post("/fees/{fee_charge_id}/waive", summary="Log a fee waiver")
def waive_fee(fee_charge_id: str, payload: FeeWaiverCreate,
              session: Session = Depends(db), actor_name: str = Depends(actor),
              key: str | None = Depends(idempotency_key)):
    def work(op):
        waiver = WaiverService(session).waive_fee(
            fee_charge_id, amount_paise=payload.waived_paise, reason=payload.reason,
            approved_by=payload.approved_by, approval_ref=payload.approval_ref,
            operation_id=op.operation_id)
        return {"waiver": s.waiver(waiver), "voucher_id": waiver.voucher_id}

    return run_operation(session, operation_type="FEE_WAIVE", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "fee_charge_id": fee_charge_id},
                         actor_name=actor_name, account_id=None, fn=work)


# ---- EMI interest waiver --------------------------------------------------
@router.get("/accounts/{account_id}/interest-entries",
            summary="Posted EMI interest available to waive")
def interest_entries(account_id: str, limit: int = Query(default=50, le=200),
                     session: Session = Depends(db)):
    from sqlalchemy import select

    rows = list(session.scalars(
        select(LedgerEntry).where(LedgerEntry.account_id == account_id,
                                  LedgerEntry.ledger_code == "EMI_INTEREST",
                                  LedgerEntry.entry_direction == "C")
        .order_by(LedgerEntry.posted_at.desc()).limit(limit)))
    return {"items": [s.entry(e) for e in rows], "count": len(rows)}


@router.get("/interest-entries/{entry_id}/waiver-eligibility",
            summary="Would the program's EMI interest waiver policy allow this?")
def interest_waiver_eligibility(entry_id: str, amount_paise: int | None = None,
                                session: Session = Depends(db)):
    entry = session.get(LedgerEntry, entry_id)
    if not entry:
        raise NotFound("ledger entry not found", details={"entry_id": entry_id})
    return WaiverService(session).eligibility(
        entry.account_id, waiver_type="EMI_INTEREST",
        amount_paise=(amount_paise if amount_paise is not None
                      else entry.transaction_amount_paise))


@router.get("/accounts/{account_id}/charges",
            summary="Unified fees, EMI interest, and accrued finance/late charges with lifecycle state")
def list_charges(account_id: str, session: Session = Depends(db)):
    from sqlalchemy import select
    from cms.models import FinancialCharge, LatePaymentCharge

    fees = [s.fee_charge(f) for f in FeeService(session).list(account_id)]
    interest = [
        {**s.entry(e), "lifecycle_state": "BILLED" if e.is_billed else "ACCRUED_UNBILLED"}
        for e in session.scalars(
            select(LedgerEntry).where(
                LedgerEntry.account_id == account_id,
                LedgerEntry.ledger_code == "EMI_INTEREST",
                LedgerEntry.entry_direction == "C")
            .order_by(LedgerEntry.posted_at.desc()).limit(50))
    ]
    fc_accruals = [
        {"financial_charge_id": r.financial_charge_id, "accrual_date": r.accrual_date.isoformat(),
         "basis_paise": r.basis_paise, "rate_bp": r.rate_bp, "amount_paise": r.amount_paise,
         "lifecycle_state": r.charge_state, "voucher_id": r.voucher_id}
        for r in session.scalars(
            select(FinancialCharge).where(FinancialCharge.account_id == account_id)
            .order_by(FinancialCharge.accrual_date.desc()).limit(50))
    ]
    lpc_accruals = [
        {"late_payment_charge_id": r.late_payment_charge_id, "bill_id": r.bill_id,
         "accrual_date": r.accrual_date.isoformat(), "basis_paise": r.basis_paise,
         "amount_paise": r.amount_paise, "gst_paise": r.gst_paise,
         "lifecycle_state": r.charge_state, "voucher_id": r.voucher_id}
        for r in session.scalars(
            select(LatePaymentCharge).where(LatePaymentCharge.account_id == account_id)
            .order_by(LatePaymentCharge.accrual_date.desc()).limit(50))
    ]
    return {"account_id": account_id, "fees": fees, "emi_interest": interest,
            "financial_charges": fc_accruals, "late_payment_charges": lpc_accruals}


@router.post("/interest-entries/{entry_id}/waive", summary="Log an EMI interest waiver")
def waive_interest(entry_id: str, payload: InterestWaiverCreate,
                   session: Session = Depends(db), actor_name: str = Depends(actor),
                   key: str | None = Depends(idempotency_key)):
    def work(op):
        waiver = WaiverService(session).waive_emi_interest(
            entry_id, amount_paise=payload.waived_paise, reason=payload.reason,
            approved_by=payload.approved_by, approval_ref=payload.approval_ref,
            operation_id=op.operation_id)
        return {"waiver": s.waiver(waiver), "voucher_id": waiver.voucher_id}

    return run_operation(session, operation_type="INTEREST_WAIVE", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "entry_id": entry_id},
                         actor_name=actor_name, account_id=None, fn=work)
