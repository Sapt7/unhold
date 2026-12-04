from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from cms.api import serializers as s
from cms.api.deps import actor, db, idempotency_key, run_operation
from cms.schemas import (DisputeOpen, DisputeResolve, DisputeStage,
                         ProvisionalCredit)
from cms.services.disputes import DisputeService
from cms.services.limits import LimitsService

router = APIRouter(tags=["Disputes"])


@router.post("/accounts/{account_id}/disputes", status_code=201,
             summary="Raise a dispute - holds the amount, posts nothing")
def open_dispute(account_id: str, payload: DisputeOpen, session: Session = Depends(db),
                 actor_name: str = Depends(actor),
                 key: str | None = Depends(idempotency_key)):
    def work(op):
        dispute = DisputeService(session).open(
            account_id, amount_paise=payload.amount_paise, entry_id=payload.entry_id,
            stage=payload.stage, reason=payload.reason,
            paid_portion_paise=payload.paid_portion_paise,
            operation_id=op.operation_id)
        return {"dispute": s.dispute(dispute),
                "limits": s.limits(LimitsService(session).get(account_id))}

    return run_operation(session, operation_type="DISPUTE_OPEN", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)


@router.get("/accounts/{account_id}/disputes", summary="Disputes on an account")
def list_disputes(account_id: str, session: Session = Depends(db)):
    rows = DisputeService(session).list(account_id)
    return {"items": [s.dispute(d) for d in rows], "count": len(rows)}


@router.post("/disputes/{dispute_id}/provisional-credit",
             summary="Grant a temporary credit - releases the hold")
def provisional_credit(dispute_id: str, payload: ProvisionalCredit,
                       session: Session = Depends(db), actor_name: str = Depends(actor),
                       key: str | None = Depends(idempotency_key)):
    def work(op):
        dispute = DisputeService(session).provisional_credit(
            dispute_id, amount_paise=payload.amount_paise)
        return {"dispute": s.dispute(dispute),
                "limits": s.limits(LimitsService(session).get(dispute.account_id))}

    return run_operation(session, operation_type="DISPUTE_CREDIT", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "dispute_id": dispute_id},
                         actor_name=actor_name, account_id=None, fn=work)


@router.post("/disputes/{dispute_id}/advance",
             summary="Move a chargeback to its next stage")
def advance_dispute(dispute_id: str, payload: DisputeStage,
                    session: Session = Depends(db), actor_name: str = Depends(actor),
                    key: str | None = Depends(idempotency_key)):
    def work(op):
        dispute = DisputeService(session).advance(dispute_id, stage=payload.stage)
        return {"dispute": s.dispute(dispute)}

    return run_operation(session, operation_type="DISPUTE_ADVANCE", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "dispute_id": dispute_id},
                         actor_name=actor_name, account_id=None, fn=work)


@router.post("/disputes/{dispute_id}/resolve", summary="Resolve a dispute")
def resolve_dispute(dispute_id: str, payload: DisputeResolve,
                    session: Session = Depends(db), actor_name: str = Depends(actor),
                    key: str | None = Depends(idempotency_key)):
    def work(op):
        dispute = DisputeService(session).get(dispute_id)
        result = DisputeService(session).resolve(
            dispute_id, merchant_liable=payload.merchant_liable,
            amount_paise=payload.amount_paise, reason=payload.reason,
            operation_id=op.operation_id)
        return {"resolution": result,
                "limits": s.limits(LimitsService(session).get(dispute.account_id))}

    return run_operation(session, operation_type="DISPUTE_RESOLVE", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "dispute_id": dispute_id},
                         actor_name=actor_name, account_id=None, fn=work)
