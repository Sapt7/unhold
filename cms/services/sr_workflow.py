"""Service-request workflow helpers: SLA state, escalation, assignment and the
human-readable effect preview an approver sees before executing an NSTP request.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import IllegalState, NotFound, ValidationFailed
from cms.core.ids import new
from cms.models import ServiceRequest, ServiceRequestNote

TERMINAL = ("RESOLVED", "REJECTED", "CANCELLED")
PRIORITY_LADDER = ("LOW", "NORMAL", "HIGH", "URGENT")
SLA_HOURS = {"URGENT": 4, "HIGH": 24, "NORMAL": 48, "LOW": 72}

#: Fallback owning team when a request was raised outside the catalogue.
CATEGORY_TEAM = {"COMPLAINT": "SERVICE_QUALITY", "REQUEST": "CARD_OPS", "QUERY": "CARD_OPS"}
TYPE_TEAM = {"CHARGEBACK": "DISPUTES", "FRAUD": "DISPUTES", "UNRECOGNISED_AUTHORISATION": "DISPUTES",
             "ONE_TIME_SETTLEMENT": "COLLECTIONS", "LOAN_CONVERSION": "LOAN_OPS",
             "LOAN_FORECLOSURE": "LOAN_OPS", "LOAN_CANCELLATION": "LOAN_OPS",
             "EMI_SCHEDULE": "LOAN_OPS", "INTEREST_WAIVER": "LOAN_OPS"}


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def sla_state(r: ServiceRequest, now: datetime | None = None) -> dict[str, Any]:
    """ON_TRACK / AT_RISK / BREACHED for open work, MET / MISSED once closed."""
    now = now or datetime.now(timezone.utc)
    due = _utc(r.sla_due_at)
    if not due:
        return {"sla_state": "NONE", "sla_remaining_minutes": None}
    if r.service_request_status in TERMINAL:
        closed = _utc(r.resolved_at) or _utc(r.updated_at) or now
        return {"sla_state": "MET" if closed <= due else "MISSED",
                "sla_remaining_minutes": None}
    remaining = (due - now).total_seconds() / 60
    created = _utc(r.created_at) or now
    window = max(1.0, (due - created).total_seconds() / 60)
    if remaining < 0:
        state = "BREACHED"
    elif remaining < window * 0.25:
        state = "AT_RISK"
    else:
        state = "ON_TRACK"
    return {"sla_state": state, "sla_remaining_minutes": int(remaining)}


def default_team_code(category: str, request_type: str) -> str:
    return TYPE_TEAM.get(request_type) or CATEGORY_TEAM.get(category, "CARD_OPS")


def _note(session: Session, request_id: str, text: str, author: str) -> None:
    session.add(ServiceRequestNote(note_id=new("service_request"),
                                   service_request_id=request_id, note=text, author=author))


def assign(session: Session, request: ServiceRequest, *, actor: str,
           team_id: str | None = None, assigned_to: str | None = None,
           clear_assignee: bool = False) -> ServiceRequest:
    from cms.models import Team

    if request.service_request_status in TERMINAL:
        raise IllegalState("closed requests cannot be reassigned",
                           details={"status": request.service_request_status})
    changes = []
    if team_id is not None:
        team = session.get(Team, team_id)
        if not team:
            raise NotFound("team not found", details={"team_id": team_id})
        if request.assigned_team_id != team_id:
            request.assigned_team_id = team_id
            changes.append(f"team → {team.team_name}")
    if assigned_to or clear_assignee:
        new_owner = assigned_to or None
        if request.assigned_to != new_owner:
            request.assigned_to = new_owner
            changes.append(f"assignee → {new_owner or 'unassigned'}")
    if changes:
        _note(session, request.service_request_id, "Reassigned: " + ", ".join(changes), actor)
    session.flush()
    return request


def escalate(session: Session, request: ServiceRequest, *, actor: str, reason: str,
             assigned_to: str | None = None) -> ServiceRequest:
    if request.service_request_status in TERMINAL:
        raise IllegalState("closed requests cannot be escalated",
                           details={"status": request.service_request_status})
    if not reason or not reason.strip():
        raise ValidationFailed("an escalation reason is required", code="REASON_REQUIRED")
    now = datetime.now(timezone.utc)
    current = request.priority if request.priority in PRIORITY_LADDER else "NORMAL"
    idx = PRIORITY_LADDER.index(current)
    new_priority = PRIORITY_LADDER[min(idx + 1, len(PRIORITY_LADDER) - 1)]
    request.priority = new_priority
    request.escalation_level = int(request.escalation_level or 0) + 1
    request.escalated_at = now
    tightened = now + timedelta(hours=SLA_HOURS[new_priority])
    due = _utc(request.sla_due_at)
    if due is None or due < now or tightened < due:
        request.sla_due_at = tightened
    if assigned_to:
        request.assigned_to = assigned_to
    _note(session, request.service_request_id,
          f"Escalated to level {request.escalation_level} (priority {current} → {new_priority})"
          f"{' and assigned to ' + assigned_to if assigned_to else ''}: {reason}", actor)
    session.flush()
    return request


# ---------------------------------------------------------------------------
# Effect preview
# ---------------------------------------------------------------------------
def _inr(paise: int | None) -> str:
    if paise is None:
        return "—"
    rupees = paise / 100
    whole, frac = f"{rupees:.2f}".split(".")
    sign = "-" if whole.startswith("-") else ""
    whole = whole.lstrip("-")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups) + "," + tail
    return f"{sign}₹{whole}.{frac}"


def preview(session: Session, request: ServiceRequest) -> dict[str, Any]:
    """What approving this request will do, in words an approver can check."""
    from cms.models import (AccountLimits, BeneficiaryBankAccount, Card, FeeCharge,
                            LedgerEntry, Loan)
    from cms.services.ledger import LedgerService

    p = request.parameters or {}
    code = request.catalogue_code or request.service_request_type
    effects: list[dict[str, str]] = []
    summary = None
    money: int | None = None
    irreversible = False
    warnings: list[str] = []

    def card_label(card_id: str | None) -> str:
        card = session.get(Card, card_id) if card_id else None
        return f"{card.card_network} •••• {card.card_last_four_digits}" if card else (card_id or "—")

    limits = (session.scalar(select(AccountLimits).where(
        AccountLimits.account_id == request.account_id)) if request.account_id else None)

    if code == "FEE_WAIVER":
        fee = session.get(FeeCharge, p.get("fee_charge_id")) if p.get("fee_charge_id") else None
        amt = int(p.get("amount_paise") or (fee.fee_amount_paise - (fee.waived_amount_paise or 0) if fee else 0))
        money = amt
        if fee:
            remaining = fee.fee_amount_paise - (fee.waived_amount_paise or 0)
            summary = (f"Waive {_inr(amt)} on {fee.fee_type.replace('_', ' ').title()} "
                       f"#{fee.charge_number} (fee {_inr(fee.fee_amount_paise)}, "
                       f"{_inr(remaining)} not yet waived)")
            effects += [{"label": "Fee", "value": f"{fee.fee_type.replace('_', ' ').title()} #{fee.charge_number}"},
                        {"label": "Waiver amount", "value": _inr(amt)},
                        {"label": "Remaining after approval", "value": _inr(max(0, remaining - amt))},
                        {"label": "Ledger effect", "value": "Fee income reversed with its GST; receivable reduced"}]
            if amt > remaining:
                warnings.append("Requested amount exceeds the unwaived fee — execution will be refused.")
    elif code in ("INTEREST_WAIVER", "EMI_INTEREST_WAIVER"):
        entry = session.get(LedgerEntry, p.get("entry_id")) if p.get("entry_id") else None
        amt = int(p.get("amount_paise") or (entry.transaction_amount_paise if entry else 0))
        money = amt
        summary = f"Waive {_inr(amt)} of EMI interest" + (f" on posting #{entry.transaction_number}" if entry else "")
        effects.append({"label": "Ledger effect", "value": "EMI interest income reversed; receivable reduced"})
    elif code in ("LIMIT_INCREASE", "LIMIT_DECREASE"):
        new_lim = int(p.get("new_allocated_limit_paise") or p.get("requested_limit_paise") or 0)
        cur = limits.account_allocated_limit if limits else None
        money = new_lim
        verb = "Raise" if code == "LIMIT_INCREASE" else "Lower"
        summary = f"{verb} the credit limit from {_inr(cur)} to {_inr(new_lim)}"
        effects += [{"label": "Current limit", "value": _inr(cur)},
                    {"label": "New limit", "value": _inr(new_lim)},
                    {"label": "Change", "value": _inr(new_lim - (cur or 0))}]
        if limits and code == "LIMIT_DECREASE" and new_lim < limits.account_used_limit:
            warnings.append("New limit is below the amount already used — the account goes over-limit.")
    elif code == "ACCOUNT_CLOSURE":
        bal = LedgerService(session).balance(request.account_id).total_outstanding_paise
        irreversible = True
        summary = "Close the account permanently"
        effects.append({"label": "Outstanding now", "value": _inr(bal)})
        if bal > 0:
            warnings.append("The account still has an outstanding balance — closure will be refused.")
    elif code in ("CARD_BLOCK", "CARD_UNBLOCK", "CARD_REPLACEMENT", "CARD_ACTIVATION", "CARD_PIN_RESET"):
        mode = str(p.get("mode") or "").upper()
        verbs = {"CARD_BLOCK": f"{'Permanently' if mode == 'PERMANENT' else 'Temporarily'} block",
                 "CARD_UNBLOCK": "Lift the temporary block on", "CARD_REPLACEMENT": "Replace",
                 "CARD_ACTIVATION": "Activate", "CARD_PIN_RESET": "Send a PIN-set link for"}
        summary = f"{verbs[code]} card {card_label(p.get('card_id'))}"
        irreversible = code == "CARD_BLOCK" and mode == "PERMANENT"
        if code == "CARD_REPLACEMENT":
            effects.append({"label": "Replacement fee", "value": "Charged" if p.get("charge_fee") else "Not charged"})
    elif code in ("SUPPLEMENTARY_CARD", "ADDON_CARD"):
        holder = p.get("holder_name") or "the primary cardholder"
        summary = f"Issue a {p.get('network') or 'VISA'} {'add-on' if code == 'ADDON_CARD' else 'supplementary'} card to {holder}"
        if p.get("relationship"):
            effects.append({"label": "Relationship", "value": str(p["relationship"]).title()})
    elif code == "CHANNEL_LIMIT_TOGGLE":
        ctl = p.get("controls") or {}
        on = [k.replace("_", " ") for k, v in ctl.items() if v]
        off = [k.replace("_", " ") for k, v in ctl.items() if not v]
        summary = f"Update channel controls on card {card_label(p.get('card_id'))}"
        if on:
            effects.append({"label": "Enabled", "value": ", ".join(on)})
        if off:
            effects.append({"label": "Disabled", "value": ", ".join(off)})
        for ch, cap in (p.get("channel_limits") or {}).items():
            effects.append({"label": f"{ch.title()} cap", "value": _inr(cap)})
    elif code == "CHARGEBACK":
        amt = int(p.get("amount_paise") or 0)
        money = amt
        entry = session.get(LedgerEntry, p.get("entry_id")) if p.get("entry_id") else None
        summary = f"Raise a chargeback for {_inr(amt)}" + (f" on posting #{entry.transaction_number}" if entry else "")
        effects.append({"label": "Limit effect", "value": "Amount moves to Dispute / Surplus Hold until resolved"})
    elif code == "SURPLUS_WITHDRAWAL":
        amt = int(p.get("amount_paise") or 0)
        money = amt
        ben = session.get(BeneficiaryBankAccount, p.get("beneficiary_id")) if p.get("beneficiary_id") else None
        dest = f"{ben.bank_name} {ben.account_number_masked}" if ben else "the beneficiary"
        summary = f"Pay {_inr(amt)} of surplus out to {dest}"
        irreversible = True
        effects.append({"label": "Ledger effect", "value": "Surplus liability debited, bank clearing credited"})
    elif code == "ONE_TIME_SETTLEMENT":
        bal = LedgerService(session).balance(request.account_id).total_outstanding_paise
        amt = p.get("settlement_amount_paise")
        if amt is None and p.get("waiver_amount_paise") is not None:
            amt = max(100, bal - int(p["waiver_amount_paise"]))
        amt = int(amt or bal)
        money = amt
        summary = f"Settle the account for {_inr(amt)} against {_inr(bal)} outstanding"
        effects += [{"label": "Outstanding", "value": _inr(bal)},
                    {"label": "Settlement amount", "value": _inr(amt)},
                    {"label": "Waived on payment", "value": _inr(max(0, bal - amt))},
                    {"label": "Pay by", "value": str(p.get("payment_due_date") or "15 days from approval")}]
    elif code in ("LOAN_FORECLOSURE", "LOAN_CANCELLATION"):
        loan = session.get(Loan, p.get("loan_id")) if p.get("loan_id") else None
        summary = f"{'Foreclose' if code == 'LOAN_FORECLOSURE' else 'Cancel'} loan #{loan.loan_number if loan else p.get('loan_id')}"
        irreversible = True
    elif code == "LOAN_CONVERSION":
        summary = f"Convert purchases to EMI over {p.get('tenure_months', '—')} months"
    elif code == "ADDRESS_CHANGE":
        summary = f"Change the {str(p.get('address_type') or 'correspondence').lower()} address"
        effects.append({"label": "New address", "value": ", ".join(
            str(p[k]) for k in ("line1", "line2", "city", "state", "pincode") if p.get(k))})
    elif code == "CONTACT_UPDATE":
        summary = "Update customer contact details"
        if p.get("mobile"):
            effects.append({"label": "Mobile", "value": str(p["mobile"])})
        if p.get("email"):
            effects.append({"label": "E-mail", "value": str(p["email"])})
    elif code == "ACCOUNT_UNBLOCK":
        summary = "Lift the temporary account freeze"

    if not summary:
        summary = (request.subject or code.replace("_", " ").title())
    if not effects:
        effects = [{"label": k.replace("_", " ").replace(" paise", "").capitalize(),
                    "value": _inr(v) if k.endswith("_paise") and isinstance(v, int) else str(v)}
                   for k, v in p.items() if v not in (None, "", {}, [])]
    return {"service_request_id": request.service_request_id, "code": code,
            "summary": summary, "effects": effects, "amount_paise": money,
            "irreversible": irreversible, "warnings": warnings,
            "executes_on_approval": bool(request.account_id and request.parameters)}
