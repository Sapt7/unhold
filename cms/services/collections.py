"""Collections workbench.

The delinquency engine decides *how late* an account is. This module records what
the desk *does* about it: who owns the account, every contact attempt, promises to
pay and the settlement or write-off that ends the effort.

A promise to pay is never stored with a status. It is evaluated on read against the
repayments received after it was taken, so it cannot drift from the ledger.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cms.core import clock
from cms.core.errors import Conflict, NotFound, ValidationFailed
from cms.core.ids import new
from cms.domain.enums import LedgerEvent
from cms.models import (Account, CollectionAction, CollectionAssignment, Customer,
                        Delinquency, LedgerVoucher, OtsCase, OutboundCampaignTask,
                        Program, ServiceRequest, VoiceSession)

CHANNELS = ("CALL", "SMS", "EMAIL", "WHATSAPP", "FIELD_VISIT")
OUTCOMES = ("CONNECTED", "NO_ANSWER", "WRONG_NUMBER", "REFUSED", "CALLBACK", "PROMISED",
            "DISPUTED", "SWITCHED_OFF")
BUCKET_ORDER = ("CURRENT", "BUCKET_1_29", "BUCKET_30_59", "BUCKET_60_89",
                "BUCKET_90_PLUS", "NPA", "WRITE_OFF")


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class CollectionsService:
    def __init__(self, session: Session):
        self.session = session

    # ---- promises to pay ----------------------------------------------------
    def _paid_since(self, account_id: str, since: datetime) -> int:
        since = _utc(since)
        rows = self.session.scalars(
            select(LedgerVoucher).where(
                LedgerVoucher.account_id == account_id,
                LedgerVoucher.event_type == LedgerEvent.REPAYMENT_RECEIPT.value))
        return sum(v.total_credit_paise for v in rows
                   if _utc(v.posted_at) and _utc(v.posted_at) >= since)

    def ptp_status(self, action: CollectionAction) -> dict[str, Any]:
        paid = self._paid_since(action.account_id, action.acted_at)
        promised = int(action.ptp_amount_paise or 0)
        if promised and paid >= promised:
            status = "KEPT"
        elif action.ptp_date and clock.today() > action.ptp_date:
            status = "BROKEN"
        else:
            status = "OPEN"
        return {"status": status, "paid_since_paise": paid,
                "shortfall_paise": max(0, promised - paid)}

    # ---- serialisation ------------------------------------------------------
    def action_dict(self, a: CollectionAction) -> dict[str, Any]:
        out = {"action_id": a.action_id, "account_id": a.account_id,
               "action_type": a.action_type, "channel": a.channel, "outcome": a.outcome,
               "ptp_date": a.ptp_date.isoformat() if a.ptp_date else None,
               "ptp_amount_paise": a.ptp_amount_paise,
               "next_action_date": a.next_action_date.isoformat() if a.next_action_date else None,
               "note": a.note, "actor": a.actor, "reference_id": a.reference_id,
               "acted_at": _utc(a.acted_at).isoformat()}
        if a.action_type == "PTP":
            out["ptp"] = self.ptp_status(a)
        return out

    def _assignment(self, account_id: str) -> CollectionAssignment | None:
        return self.session.scalar(select(CollectionAssignment).where(
            CollectionAssignment.account_id == account_id))

    def _actions(self, account_id: str) -> list[CollectionAction]:
        return list(self.session.scalars(
            select(CollectionAction).where(CollectionAction.account_id == account_id)
            .order_by(CollectionAction.acted_at.desc())))

    # ---- queue --------------------------------------------------------------
    def _delinquent(self) -> list[tuple[Account, Delinquency]]:
        rows = self.session.execute(
            select(Account, Delinquency).join(
                Delinquency, Delinquency.account_id == Account.account_id)
            .where((Delinquency.dpd > 0) | (Delinquency.overdue_amount_paise > 0)))
        return [(a, d) for a, d in rows]

    def queue(self, *, actor: str | None = None, scope: str = "all",
              bucket: str | None = None, ptp: str | None = None) -> dict[str, Any]:
        from cms.services.ledger import LedgerService

        ledger = LedgerService(self.session)
        customers = {c.customer_id: c for c in self.session.scalars(select(Customer))}
        programs = {p.program_id: p for p in self.session.scalars(select(Program))}
        today = clock.today()
        items = []
        for account, d in self._delinquent():
            assignment = self._assignment(account.account_id)
            actions = self._actions(account.account_id)
            last_contact = next((x for x in actions if x.action_type == "CONTACT"), None)
            last_ptp = next((x for x in actions if x.action_type == "PTP"), None)
            ptp_state = self.ptp_status(last_ptp) if last_ptp else None
            task = self.session.scalar(
                select(OutboundCampaignTask).where(
                    OutboundCampaignTask.account_id == account.account_id)
                .order_by(OutboundCampaignTask.created_at.desc()))
            ots = self.session.scalar(
                select(OtsCase).where(OtsCase.account_id == account.account_id)
                .order_by(OtsCase.created_at.desc()))
            cust = customers.get(account.customer_id)
            prog = programs.get(account.program_id)
            next_action = assignment.next_action_date if assignment else None
            item = {
                "account_id": account.account_id, "account_number": account.account_number,
                "customer_id": account.customer_id,
                "customer_name": cust.customer_full_name if cust else None,
                "mobile": cust.customer_mobile_number if cust else None,
                "program_id": account.program_id,
                "program_name": prog.program_name if prog else account.program_id,
                "account_status": account.account_status,
                "dpd": d.dpd, "bucket": d.bucket,
                "overdue_paise": d.overdue_amount_paise,
                "outstanding_paise": ledger.balance(account.account_id).total_outstanding_paise,
                "oldest_due_date": d.oldest_due_date.isoformat() if d.oldest_due_date else None,
                "assigned_to": assignment.assigned_to if assignment else None,
                "next_action_date": next_action.isoformat() if next_action else None,
                "action_due": bool(next_action and next_action <= today),
                "last_contact": self.action_dict(last_contact) if last_contact else None,
                "ptp": ({**self.action_dict(last_ptp)} if last_ptp else None),
                "ptp_status": ptp_state["status"] if ptp_state else None,
                "campaign_task": ({"task_id": task.task_id, "campaign_type": task.campaign_type,
                                   "status": task.status} if task else None),
                "ots_status": ots.status if ots else None,
                "touches": len(actions),
            }
            items.append(item)

        summary = {
            "accounts": len(items),
            "overdue_paise": sum(i["overdue_paise"] for i in items),
            "unassigned": sum(1 for i in items if not i["assigned_to"]),
            "mine": sum(1 for i in items if actor and i["assigned_to"] == actor),
            "actions_due": sum(1 for i in items if i["action_due"]),
            "ptp": {k: sum(1 for i in items if i["ptp_status"] == k)
                    for k in ("OPEN", "KEPT", "BROKEN")},
            "by_bucket": {},
        }
        for i in items:
            b = summary["by_bucket"].setdefault(i["bucket"], {"count": 0, "overdue_paise": 0})
            b["count"] += 1
            b["overdue_paise"] += i["overdue_paise"]

        if scope == "mine" and actor:
            items = [i for i in items if i["assigned_to"] == actor]
        elif scope == "unassigned":
            items = [i for i in items if not i["assigned_to"]]
        elif scope == "due":
            items = [i for i in items if i["action_due"]]
        if bucket:
            items = [i for i in items if i["bucket"] == bucket]
        if ptp:
            items = [i for i in items if i["ptp_status"] == ptp]
        items.sort(key=lambda i: (-i["dpd"], -i["overdue_paise"]))
        return {"items": items, "count": len(items), "summary": summary}

    # ---- detail -------------------------------------------------------------
    def detail(self, account_id: str) -> dict[str, Any]:
        from cms.api import serializers as s
        from cms.models import BucketBalance
        from cms.services.ledger import LedgerService

        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        cust = self.session.get(Customer, account.customer_id)
        prog = self.session.get(Program, account.program_id)
        d = self.session.scalar(select(Delinquency).where(Delinquency.account_id == account_id))
        assignment = self._assignment(account_id)
        tasks = list(self.session.scalars(
            select(OutboundCampaignTask).where(OutboundCampaignTask.account_id == account_id)
            .order_by(OutboundCampaignTask.created_at.desc())))
        sessions = list(self.session.scalars(
            select(VoiceSession).where(VoiceSession.account_id == account_id)
            .order_by(VoiceSession.started_at.desc()).limit(10)))
        ots_cases = list(self.session.scalars(
            select(OtsCase).where(OtsCase.account_id == account_id)
            .order_by(OtsCase.created_at.desc())))
        ots_requests = list(self.session.scalars(
            select(ServiceRequest).where(
                ServiceRequest.account_id == account_id,
                ServiceRequest.service_request_type == "ONE_TIME_SETTLEMENT")
            .order_by(ServiceRequest.created_at.desc())))
        balance = LedgerService(self.session).balance(account_id).to_dict()
        return {
            "account": s.account(account),
            "customer": {"customer_id": cust.customer_id, "name": cust.customer_full_name,
                         "mobile": cust.customer_mobile_number,
                         "email": cust.customer_email_id} if cust else None,
            "program": {"program_id": prog.program_id, "program_name": prog.program_name} if prog else None,
            "balance": balance,
            "delinquency": s.delinquency(d) if d else None,
            "bucket_balances": [s.bucket_balance(b) for b in self.session.scalars(
                select(BucketBalance).where(BucketBalance.account_id == account_id)
                .order_by(BucketBalance.max_dpd.desc()))],
            "assignment": ({"assigned_to": assignment.assigned_to, "queue": assignment.queue,
                            "assigned_by": assignment.assigned_by,
                            "next_action_date": assignment.next_action_date.isoformat()
                            if assignment.next_action_date else None,
                            "updated_at": _utc(assignment.updated_at).isoformat()}
                           if assignment else None),
            "actions": [self.action_dict(a) for a in self._actions(account_id)],
            "campaign_tasks": [{"task_id": t.task_id, "campaign_type": t.campaign_type,
                                "status": t.status, "trigger_reason": t.trigger_reason,
                                "scheduled_for": t.scheduled_for.isoformat() if t.scheduled_for else None,
                                "ots_eligible": t.ots_eligible,
                                "voice_session_id": t.voice_session_id,
                                "outcome_summary": t.outcome_summary} for t in tasks],
            "voice_sessions": [{"session_id": v.voice_session_id, "started_at": _utc(v.started_at).isoformat(),
                                "direction": v.direction, "outcome": v.outcome,
                                "summary": v.summary, "escalated": v.escalated} for v in sessions],
            "ots_cases": [s.ots_case(o) for o in ots_cases],
            "ots_requests": [s.service_request(r) for r in ots_requests],
        }

    # ---- mutations ------------------------------------------------------------
    def _require_account(self, account_id: str) -> Account:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        return account

    def _touch_assignment(self, account_id: str, actor: str, *,
                          next_action_date: date | None = None) -> CollectionAssignment:
        assignment = self._assignment(account_id)
        if not assignment:
            assignment = CollectionAssignment(
                assignment_id=new("collection_assignment"), account_id=account_id,
                assigned_to=None, assigned_by=actor)
            self.session.add(assignment)
        if next_action_date is not None:
            assignment.next_action_date = next_action_date
        return assignment

    def log_contact(self, account_id: str, *, channel: str, outcome: str, actor: str,
                    note: str | None = None,
                    next_action_date: date | None = None) -> CollectionAction:
        self._require_account(account_id)
        channel, outcome = channel.upper(), outcome.upper()
        if channel not in CHANNELS:
            raise ValidationFailed("unknown contact channel", code="BAD_CHANNEL",
                                   details={"allowed": list(CHANNELS)})
        if outcome not in OUTCOMES:
            raise ValidationFailed("unknown contact outcome", code="BAD_OUTCOME",
                                   details={"allowed": list(OUTCOMES)})
        if next_action_date and next_action_date < clock.today():
            raise ValidationFailed("next action date cannot be in the past",
                                   code="BAD_NEXT_ACTION_DATE")
        action = CollectionAction(
            action_id=new("collection_action"), account_id=account_id,
            action_type="CONTACT", channel=channel, outcome=outcome, note=note,
            next_action_date=next_action_date, actor=actor)
        self.session.add(action)
        self._touch_assignment(account_id, actor, next_action_date=next_action_date)
        self.session.flush()
        return action

    def promise_to_pay(self, account_id: str, *, ptp_date: date, amount_paise: int,
                       actor: str, note: str | None = None,
                       channel: str | None = None) -> CollectionAction:
        from cms.services.ledger import LedgerService

        self._require_account(account_id)
        if ptp_date < clock.today():
            raise ValidationFailed("a promise to pay cannot be dated in the past",
                                   code="BAD_PTP_DATE")
        if amount_paise <= 0:
            raise ValidationFailed("promised amount must be positive", code="BAD_PTP_AMOUNT")
        outstanding = LedgerService(self.session).balance(account_id).total_outstanding_paise
        if amount_paise > outstanding:
            raise Conflict("promised amount exceeds the total outstanding",
                           code="PTP_EXCEEDS_OUTSTANDING",
                           details={"outstanding_paise": outstanding,
                                    "promised_paise": amount_paise})
        open_ptp = next((a for a in self._actions(account_id)
                         if a.action_type == "PTP" and self.ptp_status(a)["status"] == "OPEN"),
                        None)
        if open_ptp:
            raise Conflict("an open promise to pay already exists on this account",
                           code="PTP_ALREADY_OPEN",
                           details={"action_id": open_ptp.action_id,
                                    "ptp_date": open_ptp.ptp_date.isoformat()})
        action = CollectionAction(
            action_id=new("collection_action"), account_id=account_id, action_type="PTP",
            channel=(channel or "CALL").upper(), outcome="PROMISED", ptp_date=ptp_date,
            ptp_amount_paise=amount_paise, next_action_date=ptp_date, note=note,
            actor=actor)
        self.session.add(action)
        self._touch_assignment(account_id, actor, next_action_date=ptp_date)
        for task in self.session.scalars(select(OutboundCampaignTask).where(
                OutboundCampaignTask.account_id == account_id,
                OutboundCampaignTask.status.in_(["QUEUED", "IN_PROGRESS"]))):
            task.status = "PTP_CAPTURED"
            task.ptp_date = ptp_date
            task.ptp_amount_paise = amount_paise
        self.session.flush()
        return action

    def assign(self, account_id: str, *, assigned_to: str | None, actor: str,
               queue: str | None = None, note: str | None = None) -> CollectionAssignment:
        self._require_account(account_id)
        assignment = self._touch_assignment(account_id, actor)
        previous = assignment.assigned_to
        assignment.assigned_to = assigned_to or None
        assignment.assigned_by = actor
        if queue:
            assignment.queue = queue
        self.session.add(CollectionAction(
            action_id=new("collection_action"), account_id=account_id,
            action_type="ASSIGNMENT", actor=actor,
            note=(f"Assigned to {assigned_to}" if assigned_to else "Unassigned")
            + (f" (was {previous})" if previous else "") + (f" — {note}" if note else "")))
        self.session.flush()
        return assignment

    def note(self, account_id: str, *, note: str, actor: str,
             action_type: str = "NOTE", reference_id: str | None = None) -> CollectionAction:
        self._require_account(account_id)
        action = CollectionAction(
            action_id=new("collection_action"), account_id=account_id,
            action_type=action_type, note=note, actor=actor, reference_id=reference_id)
        self.session.add(action)
        self.session.flush()
        return action

    def counts_for(self, actor: str) -> dict[str, int]:
        q = self.queue(actor=actor)
        return {"accounts": q["summary"]["accounts"], "mine": q["summary"]["mine"],
                "actions_due": q["summary"]["actions_due"],
                "ptp_broken": q["summary"]["ptp"]["BROKEN"],
                "overdue_paise": q["summary"]["overdue_paise"]}


def contact_count(session: Session, account_id: str) -> int:
    return int(session.scalar(select(func.count()).where(
        CollectionAction.account_id == account_id)) or 0)
