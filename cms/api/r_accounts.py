from __future__ import annotations


from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.api import serializers as s
from cms.api.deps import actor, db, idempotency_key, run_operation
from cms.core.errors import NotFound
from cms.core.ids import new
from cms.models import AccountFormFactor, Authorisation, LimitHold
from cms.schemas import (AccountClose, AccountCreate, AccountStatusUpdate,
                         CardControlsUpdate, CardReplaceRequest, LimitAdjust,
                         UpiIssue, UpiStatus)
from cms.services.accounts import AccountService
from cms.services.blockcodes import BlockCodeService
from cms.services.cards import CardService
from cms.services.ledger import LedgerService
from cms.services.limits import LimitsService

router = APIRouter(tags=["Account Management", "Limit Management"])


@router.post("/accounts", status_code=201, summary="Open an account against a program")
def create_account(payload: AccountCreate, session: Session = Depends(db),
                   actor_name: str = Depends(actor),
                   key: str | None = Depends(idempotency_key)):
    def work(op):
        account = AccountService(session).create(
            customer_id=payload.customer_id, program_id=payload.program_id,
            allocated_limit_paise=payload.allocated_limit_paise,
            cash_limit_paise=payload.cash_limit_paise, bill_type=payload.bill_type)
        view = AccountService(session).view(account.account_id)
        return {"account": s.account(account), "limits": view["limits"]}

    return run_operation(session, operation_type="ACCOUNT_CREATE", key=key,
                         payload=payload.model_dump(mode="json"),
                         actor_name=actor_name, account_id=None, fn=work)


@router.get("/accounts/{account_id}", summary="Account detail")
def get_account(account_id: str, session: Session = Depends(db)):
    return s.account(AccountService(session).get(account_id))


@router.get("/accounts/{account_id}/view", summary="Account 360 with sub-ledgers")
def account_view(account_id: str, session: Session = Depends(db)):
    view = AccountService(session).view(account_id)
    return {
        "account": s.account(view["account"]),
        "program": s.program(view["program"]),
        "limits": view["limits"],
        "balance": view["balance"],
        "books": view["books"],
        "bills": [s.bill(b) for b in view["bills"]],
        "closure_blockers": view["closure_blockers"],
    }


@router.get("/accounts/{account_id}/transactions",
            summary="Unified posted transactions and active authorisation holds")
def list_transactions(account_id: str, limit: int = 100, session: Session = Depends(db)):
    AccountService(session).get(account_id)
    posted = [
        {**s.entry(e), "state": "POSTED"}
        for e in LedgerService(session).entries(account_id, limit=limit)
    ]
    holds = [
        {**s.authorisation(a), "state": "AUTHORISED_HOLD"}
        for a in session.scalars(
            select(Authorisation).where(
                Authorisation.account_id == account_id,
                Authorisation.authorisation_status == "AUTHORISED")
            .order_by(Authorisation.authorised_at.desc()).limit(50))
    ]
    return {"account_id": account_id, "holds": holds, "posted": posted,
            "hold_count": len(holds), "posted_count": len(posted)}


# ---- limits ---------------------------------------------------------------
@router.get("/accounts/{account_id}/form-factors",
            summary="Cards and UPI handles on the account")
def form_factors(account_id: str, session: Session = Depends(db)):
    from cms.services.form_factors import FormFactorService

    return FormFactorService(session).snapshot(account_id)


@router.post("/accounts/{account_id}/upi-handles", status_code=201,
             summary="Issue a UPI handle")
def issue_upi(account_id: str, payload: UpiIssue, session: Session = Depends(db)):
    from cms.services.form_factors import FormFactorService

    handle = FormFactorService(session).issue_upi(
        account_id, vpa=payload.vpa, card_id=payload.card_id,
        device_ref=payload.device_ref)
    return {"upi_handle_id": handle.upi_handle_id, "vpa": handle.vpa,
            "status": handle.handle_status}


@router.patch("/upi-handles/{upi_handle_id}", summary="Block or remove a UPI handle")
def update_upi(upi_handle_id: str, payload: UpiStatus, session: Session = Depends(db)):
    from cms.services.form_factors import FormFactorService

    handle = FormFactorService(session).set_status(upi_handle_id, payload.status)
    return {"upi_handle_id": handle.upi_handle_id, "status": handle.handle_status}


@router.get("/accounts/{account_id}/channel-limits",
            summary="POS, contactless, online, UPI and ATM access and caps")
def channel_limits(account_id: str, session: Session = Depends(db)):
    from cms.services.channel_limits import ChannelLimitService

    return ChannelLimitService(session).snapshot(account_id)


@router.get("/accounts/{account_id}/limits", summary="Limit position with itemised holds")
def get_limits(account_id: str, session: Session = Depends(db)):
    row = LimitsService(session).get(account_id)
    active_holds = list(session.scalars(
        select(LimitHold).where(
            LimitHold.account_id == account_id,
            LimitHold.status == "ACTIVE").order_by(LimitHold.created_at.desc())))
    data = s.limits(row)
    data["holds"] = [
        {"hold_id": h.hold_id, "hold_kind": h.hold_kind, "bucket": h.bucket,
         "amount_paise": h.amount_paise, "status": h.status,
         "authorisation_id": h.authorisation_id,
         "expires_at": h.expires_at.isoformat() if h.expires_at else None}
        for h in active_holds
    ]
    return data


@router.post("/accounts/{account_id}/limits", summary="Adjust allocated limits")
def adjust_limits(account_id: str, payload: LimitAdjust, session: Session = Depends(db),
                  actor_name: str = Depends(actor),
                  key: str | None = Depends(idempotency_key)):
    def work(op):
        row = LimitsService(session).adjust(
            account_id, new_allocated=payload.new_allocated_limit_paise,
            new_cash=payload.new_cash_limit_paise, reason=payload.reason,
            actor=actor_name)
        return {"limits": s.limits(row)}

    return run_operation(session, operation_type="LIMIT_ADJUST", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)


# ---- closure --------------------------------------------------------------
@router.get("/accounts/{account_id}/closure-preconditions",
            summary="Server-evaluated closure blockers")
def closure_preconditions(account_id: str, session: Session = Depends(db)):
    blockers = AccountService(session).closure_blockers(account_id)
    return {"account_id": account_id, "can_close": not blockers, "blockers": blockers}


@router.post("/accounts/{account_id}/close", summary="Close an account")
def close_account(account_id: str, payload: AccountClose, session: Session = Depends(db),
                  actor_name: str = Depends(actor),
                  key: str | None = Depends(idempotency_key)):
    def work(op):
        account = AccountService(session).close(account_id, reason=payload.reason,
                                                actor=actor_name)
        return {"account": s.account(account)}

    return run_operation(session, operation_type="ACCOUNT_CLOSE", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)


@router.patch("/accounts/{account_id}/status", summary="Change account status")
def set_status(account_id: str, payload: AccountStatusUpdate,
               session: Session = Depends(db), actor_name: str = Depends(actor),
               key: str | None = Depends(idempotency_key)):
    def work(op):
        account = AccountService(session).set_status(
            account_id, status=payload.status, lifecycle=payload.lifecycle,
            reason=payload.reason)
        return s.account(account)

    return run_operation(session, operation_type="ACCOUNT_STATUS", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)


# ---- instruments ----------------------------------------------------------
@router.get("/accounts/{account_id}/form-factors")
def list_form_factors(account_id: str, session: Session = Depends(db)):
    rows = list(session.scalars(
        select(AccountFormFactor).where(AccountFormFactor.account_id == account_id)))
    return {"items": [{"form_factor_id": r.account_form_factor_id,
                       "type": r.account_form_factor_type,
                       "entity_id": r.account_form_factor_entity_id,
                       "status": r.status} for r in rows]}


@router.get("/accounts/{account_id}/cards")
def list_cards(account_id: str, session: Session = Depends(db)):
    cards = CardService(session).list_for_account(account_id)
    bc = BlockCodeService(session)
    return {
        "items": [
            {**s.card(c),
             "effective_block_codes": bc.effective(account_id, card_id=c.card_id)["applied"]}
            for c in cards
        ],
        "count": len(cards),
    }


@router.get("/cards/{card_id}", summary="Card detail with effective block codes")
def get_card(card_id: str, session: Session = Depends(db)):
    c = CardService(session).get(card_id)
    bc = BlockCodeService(session).effective(c.account_id, card_id=card_id)
    return {**s.card(c), "effective_block_codes": bc["applied"],
            "restricted_actions": bc["restricted_actions"]}


@router.post("/accounts/{account_id}/cards", status_code=201, summary="Issue a card")
def issue_card(account_id: str, category: str = "VIRTUAL", network: str = "VISA",
               session: Session = Depends(db), actor_name: str = Depends(actor),
               key: str | None = Depends(idempotency_key)):
    if category not in ("VIRTUAL", "PHYSICAL", "PHYSICAL_INSTANT",
                        "PHYSICAL_PERSONALISED", "ADD_ON_CARD"):
        raise NotFound("unsupported card category", code="BAD_CARD_CATEGORY")

    def work(op):
        card = CardService(session).issue(account_id, category=category, network=network)
        session.add(AccountFormFactor(account_form_factor_id=new("form_factor"),
                                      account_id=account_id,
                                      account_form_factor_type="CARD",
                                      account_form_factor_entity_id=card.card_id))
        session.flush()
        return s.card(card)

    return run_operation(session, operation_type="CARD_ISSUE", key=key,
                         payload={"account_id": account_id, "category": category,
                                  "network": network},
                         actor_name=actor_name, account_id=account_id, fn=work)


@router.post("/cards/{card_id}/activate", summary="Activate a card")
def activate_card(card_id: str, session: Session = Depends(db),
                  actor_name: str = Depends(actor),
                  key: str | None = Depends(idempotency_key)):
    c = CardService(session).get(card_id)

    def work(op):
        return s.card(CardService(session).activate(card_id))

    return run_operation(session, operation_type="CARD_ACTIVATE", key=key,
                         payload={"card_id": card_id},
                         actor_name=actor_name, account_id=c.account_id, fn=work)


@router.patch("/cards/{card_id}/controls", summary="Update card channel controls")
def update_card_controls(card_id: str, payload: CardControlsUpdate,
                         session: Session = Depends(db),
                         actor_name: str = Depends(actor),
                         key: str | None = Depends(idempotency_key)):
    c = CardService(session).get(card_id)

    def work(op):
        return s.card(CardService(session).update_controls(
            card_id, **payload.model_dump(exclude_none=True)))

    return run_operation(session, operation_type="CARD_CONTROLS", key=key,
                         payload={**payload.model_dump(mode="json"), "card_id": card_id},
                         actor_name=actor_name, account_id=c.account_id, fn=work)


@router.post("/cards/{card_id}/replace", status_code=201, summary="Replace a card")
def replace_card(card_id: str, payload: CardReplaceRequest,
                 session: Session = Depends(db), actor_name: str = Depends(actor),
                 key: str | None = Depends(idempotency_key)):
    c = CardService(session).get(card_id)

    def work(op):
        card = CardService(session).replace(
            card_id, reason=payload.reason, charge_fee=payload.charge_fee,
            operation_id=op.operation_id)
        return s.card(card)

    return run_operation(session, operation_type="CARD_REPLACE", key=key,
                         payload={**payload.model_dump(mode="json"), "card_id": card_id},
                         actor_name=actor_name, account_id=c.account_id, fn=work)
