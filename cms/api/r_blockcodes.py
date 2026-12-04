from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.api import serializers as s
from cms.api.deps import actor, db, idempotency_key, run_operation
from cms.models import BlockCode
from cms.schemas import BlockCodeApply, BlockCodeRemove
from cms.services.blockcodes import BlockCodeService

router = APIRouter(tags=["Block Code Management"])


@router.get("/block-codes/definitions", summary="Block code definitions for a program")
def definitions(program_id: str, session: Session = Depends(db)):
    codes = BlockCodeService(session).list_definitions(program_id)
    return {"items": [s.block_code(c) for c in codes], "count": len(codes)}


@router.get("/accounts/{account_id}/restrictions",
            summary="Effective restriction set and every applied code")
def restrictions(account_id: str, session: Session = Depends(db)):
    return BlockCodeService(session).effective(account_id)


@router.get("/accounts/{account_id}/block-codes", summary="Block code history")
def history(account_id: str, session: Session = Depends(db)):
    service = BlockCodeService(session)
    applied = service.active_codes(account_id)
    audit = service.history(account_id)
    aliases = {c.block_code_id: c.block_code_alias_name for c in session.scalars(
        select(BlockCode))}
    return {
        "active": [s.applied_block_code(a, aliases.get(a.block_code_id)) for a in applied],
        "history": [{"action": a.action, "event": a.event, "actor": a.actor,
                     "reason": a.reason,
                     "occurred_at": a.occurred_at.isoformat(),
                     "alias": aliases.get(a.block_code_id),
                     "card_id": a.card_id} for a in audit],
    }


@router.get("/accounts/{account_id}/block-codes/check", summary="Would this action be allowed?")
def check_action(account_id: str, action: str, session: Session = Depends(db)):
    return BlockCodeService(session).check_action(account_id, action)


@router.post("/accounts/{account_id}/block-codes", status_code=201,
             summary="Apply a block code")
def apply_block_code(account_id: str, payload: BlockCodeApply,
                     session: Session = Depends(db), actor_name: str = Depends(actor),
                     key: str | None = Depends(idempotency_key)):
    def work(op):
        applied = BlockCodeService(session).apply(
            account_id=account_id, alias=payload.alias, reason=payload.reason,
            actor=actor_name, card_id=payload.card_id,
            event=payload.event, allow_permanent=payload.allow_permanent)
        code = session.get(BlockCode, applied.block_code_id)
        return {"applied": s.applied_block_code(applied, code.block_code_alias_name
                                                if code else None),
                "restrictions": BlockCodeService(session).effective(account_id)}

    return run_operation(session, operation_type="BLOCK_CODE_APPLY", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)


@router.delete("/applied-block-codes/{applied_block_code_id}",
               summary="Remove a block code (permanent codes are refused)")
def remove_block_code(applied_block_code_id: str, payload: BlockCodeRemove,
                      session: Session = Depends(db), actor_name: str = Depends(actor),
                      key: str | None = Depends(idempotency_key)):
    def work(op):
        applied = BlockCodeService(session).remove(
            applied_block_code_id, reason=payload.reason, actor=actor_name,
            event=payload.event)
        return {"applied_block_code_id": applied.applied_block_code_id,
                "status": applied.status,
                "restrictions": BlockCodeService(session).effective(applied.account_id)}

    return run_operation(session, operation_type="BLOCK_CODE_REMOVE", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "applied_block_code_id": applied_block_code_id},
                         actor_name=actor_name, account_id=None, fn=work)
