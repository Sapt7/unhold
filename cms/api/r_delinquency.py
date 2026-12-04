from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from cms.api import serializers as s
from cms.api.deps import actor, db, idempotency_key, run_operation
from cms.schemas import OtsCaseCreate, WriteOffRequest
from cms.services.delinquency import DelinquencyService

router = APIRouter(tags=["Delinquency Management"])


@router.get("/accounts/{account_id}/delinquency", summary="DPD, bucket and overdue amount")
def get_delinquency(account_id: str, session: Session = Depends(db)):
    record = DelinquencyService(session).get(account_id)
    if not record:
        return {"account_id": account_id, "dpd": 0, "bucket": "CURRENT",
                "overdue_amount_paise": 0, "status": "CURRENT",
                "note": "no ageing run has been performed for this account"}
    return s.delinquency(record)


@router.get("/accounts/{account_id}/delinquency/buckets",
            summary="DPD buckets with component balances")
def bucket_balances(account_id: str, session: Session = Depends(db)):
    from sqlalchemy import select

    from cms.models import BucketBalance

    rows = list(session.scalars(
        select(BucketBalance).where(BucketBalance.account_id == account_id)
        .order_by(BucketBalance.max_dpd.desc())))
    return {"account_id": account_id,
            "items": [s.bucket_balance(r) for r in rows],
            "total_paise": sum(r.total_paise for r in rows),
            "count": len(rows)}


@router.post("/accounts/{account_id}/delinquency/run",
             summary="Re-age one account")
def run_account(account_id: str, as_of: date | None = None,
                session: Session = Depends(db), actor_name: str = Depends(actor),
                key: str | None = Depends(idempotency_key)):
    def work(op):
        record = DelinquencyService(session).recompute(account_id, as_of=as_of)
        return s.delinquency(record)

    return run_operation(session, operation_type="DELINQUENCY_RUN", key=key,
                         payload={"account_id": account_id,
                                  "as_of": as_of.isoformat() if as_of else None},
                         actor_name=actor_name, account_id=account_id, fn=work)


@router.post("/delinquency/run", summary="Daily ageing run (all accounts)")
def run_all(as_of: date | None = None, session: Session = Depends(db),
            actor_name: str = Depends(actor), key: str | None = Depends(idempotency_key)):
    def work(op):
        return DelinquencyService(session).run_all(as_of=as_of)

    return run_operation(session, operation_type="DELINQUENCY_RUN_ALL", key=key,
                         payload={"as_of": as_of.isoformat() if as_of else None},
                         actor_name=actor_name, account_id=None, fn=work)


@router.post("/operations/ots-case", status_code=201,
             summary="Record a One-Time Settlement (OTS) case")
def create_ots_case(payload: OtsCaseCreate, session: Session = Depends(db),
                    actor_name: str = Depends(actor),
                    key: str | None = Depends(idempotency_key)):
    def work(op):
        case = DelinquencyService(session).create_ots_case(
            payload.account_id,
            agreed_settlement_paise=payload.agreed_settlement_paise,
            payment_due_date=payload.payment_due_date,
            approval_ref=payload.approval_ref,
            actor=actor_name, reason=payload.reason)
        return {"ots_case": s.ots_case(case)}

    return run_operation(session, operation_type="OTS_CASE_CREATE", key=key,
                         payload=payload.model_dump(mode="json"),
                         actor_name=actor_name, account_id=payload.account_id, fn=work)


@router.get("/accounts/{account_id}/ots-cases", summary="List OTS cases for an account")
def list_ots_cases(account_id: str, session: Session = Depends(db)):
    from sqlalchemy import select
    from cms.models import OtsCase
    rows = list(session.scalars(
        select(OtsCase).where(OtsCase.account_id == account_id)
        .order_by(OtsCase.created_at.desc())))
    return {"items": [s.ots_case(r) for r in rows], "count": len(rows)}


@router.post("/accounts/{account_id}/write-off", summary="Write off an account")
def write_off_account(account_id: str, payload: WriteOffRequest,
                      session: Session = Depends(db), actor_name: str = Depends(actor),
                      key: str | None = Depends(idempotency_key)):
    def work(op):
        return DelinquencyService(session).write_off(
            account_id, reason=payload.reason, actor=actor_name,
            approval_ref=payload.approval_ref, operation_id=op.operation_id)

    return run_operation(session, operation_type="ACCOUNT_WRITE_OFF", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)
