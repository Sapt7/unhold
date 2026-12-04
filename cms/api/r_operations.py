from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from cms.api.deps import db
from cms.models import Account, Card, LedgerVoucher
from cms.schemas import ValidationAuthoriseRequest
from cms.services.blockcodes import BlockCodeService
from cms.services.events import EventService
from cms.services.ledger import OperationService
from cms.services.limits import LimitsService

router = APIRouter(tags=["Operations"])


@router.get("/operations/{operation_id}", summary="Read back what an operation actually did")
def get_operation(operation_id: str, session: Session = Depends(db)):
    """The success oracle.

    A caller that timed out asks this endpoint instead of retrying, which is what
    turns 'unknown' into 'reconciled' without risking a second mutation.
    """
    op = OperationService(session).get(operation_id)
    rows = session.query(LedgerVoucher).filter(
        LedgerVoucher.operation_id == operation_id).all()
    voucher_ids: list[str] = [v.voucher_id for v in rows]
    if op.result and isinstance(op.result, dict):
        for key in ("voucher_id", "receipt_voucher_id", "reversal_voucher_id"):
            val = op.result.get(key)
            if val and val not in voucher_ids:
                voucher_ids.append(val)
        for val in op.result.get("voucher_ids") or []:
            if val and val not in voucher_ids:
                voucher_ids.append(val)

    return {
        "operation_id": op.operation_id,
        "operation_type": op.operation_type,
        "status": op.status,
        "actor": op.actor,
        "account_id": op.account_id,
        "result": op.result,
        "voucher_ids": voucher_ids,
        "created_at": op.created_at.isoformat() if op.created_at else None,
    }


@router.post("/validation/authorise-action",
             summary="Deterministic validation pipeline (no side effects)")
def validate_authorise_action(payload: ValidationAuthoriseRequest,
                              session: Session = Depends(db)):
    """Ordered fail-closed pipeline: account active -> portfolio stage ->
    instrument usable -> block-code matrix -> limit sufficient."""
    account = session.get(Account, payload.account_id)
    if not account:
        return {"allowed": False, "reason_code": "ACCOUNT_NOT_FOUND", "guard_facts": {}}

    facts = {
        "account_id": account.account_id,
        "account_status": account.account_status,
        "account_lifecycle": account.account_lifecycle,
        "action": payload.action,
    }
    if account.account_status != "ACTIVE" or account.account_lifecycle in ("CLOSED", "WRITE_OFF"):
        return {"allowed": False, "reason_code": "ACCOUNT_NOT_ACTIVE", "guard_facts": facts}

    if payload.card_id:
        card = session.get(Card, payload.card_id)
        if not card or card.account_id != account.account_id:
            return {"allowed": False, "reason_code": "CARD_NOT_FOUND", "guard_facts": facts}
        facts["card_status"] = card.card_status
        if card.card_status in ("PERM_BLOCKED", "TEMP_BLOCKED", "CRM_TEMP_BLOCKED",
                                "EXPIRED", "LOST", "STOLEN"):
            return {"allowed": False, "reason_code": "CARD_NOT_USABLE", "guard_facts": facts}

    bc = BlockCodeService(session).check_action(
        account.account_id, payload.action, card_id=payload.card_id)
    facts["block_code_check"] = bc
    if not bc["allowed"]:
        return {"allowed": False, "reason_code": "BLOCK_CODE_DENIED", "guard_facts": facts}

    if payload.amount_paise is not None and payload.amount_paise > 0:
        lim = LimitsService(session).get(account.account_id)
        avail = lim.cash_open_to_buy if payload.channel == "ATM" else lim.open_to_buy
        facts["open_to_buy_paise"] = lim.open_to_buy
        facts["cash_open_to_buy_paise"] = lim.cash_open_to_buy
        if payload.amount_paise > avail:
            return {"allowed": False, "reason_code": "LIMIT_EXCEEDED", "guard_facts": facts}

    return {"allowed": True, "reason_code": "ALLOWED", "guard_facts": facts}


@router.get("/events", summary="CMS outbox events (at-least-once stream with dedupe keys)")
def list_events(account_id: str | None = None, event_type: str | None = None,
                limit: int = Query(default=50, le=200),
                session: Session = Depends(db)):
    rows = EventService(session).list(
        account_id=account_id, event_type=event_type, limit=limit)
    return {
        "items": [
            {"event_id": e.event_id, "event_type": e.event_type,
             "dedupe_key": e.dedupe_key, "account_id": e.account_id,
             "payload": e.payload, "status": e.status,
             "occurred_at": e.occurred_at.isoformat() if e.occurred_at else None}
            for e in rows
        ],
        "count": len(rows),
    }
