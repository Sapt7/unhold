"""Customer communications: statement e-mail delivery.

Scope is deliberately narrow - the only customer communication the console shows
is the statement e-mail. Every generated statement is queued for e-mail; an
operator can re-send one. Nothing actually leaves the box (synthetic data), but
the log records recipient, attachment and delivery state exactly as a mail
gateway callback would.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import NotFound
from cms.core.ids import new
from cms.models import Account, Bill, CommunicationLog, Customer, Program
from cms.services.lookups import account_numbers


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class CommunicationService:
    def __init__(self, session: Session):
        self.session = session

    def email_statement(self, bill: Bill, *, trigger: str = "STATEMENT_RUN",
                        actor: str = "system") -> CommunicationLog:
        account = self.session.get(Account, bill.account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": bill.account_id})
        customer = self.session.get(Customer, account.customer_id)
        program = self.session.get(Program, account.program_id)
        now = datetime.now(timezone.utc)
        recipient = (customer.customer_email_id if customer else None) or ""
        statement_date = bill.statement_date.strftime("%d %b %Y") if bill.statement_date else ""
        acct_tail = str(account.account_number or "")[-4:]
        log = CommunicationLog(
            communication_id=new("communication"), account_id=account.account_id,
            customer_id=account.customer_id, bill_id=bill.bill_id, channel="EMAIL",
            template="STATEMENT", recipient=recipient or "(no e-mail on file)",
            subject=f"Your {program.program_name if program else 'card'} statement "
                    f"for {statement_date} · account ending {acct_tail}",
            attachment=f"statement_{bill.bill_number or bill.bill_id}.pdf",
            trigger=trigger, triggered_by=actor)
        if not recipient:
            log.delivery_status = "BOUNCED"
            log.failure_reason = "No e-mail address on file for the customer"
        else:
            # Deterministic synthetic gateway outcome so demos are reproducible.
            log.sent_at = now
            log.delivered_at = now + timedelta(seconds=4)
            digest = int(hashlib.sha1(f"{bill.bill_id}:{trigger}".encode()).hexdigest(), 16)
            log.delivery_status = "OPENED" if digest % 3 == 0 else "DELIVERED"
        self.session.add(log)
        self.session.flush()
        return log

    def resend(self, bill_id: str, *, actor: str, trigger: str = "RESEND") -> CommunicationLog:
        bill = self.session.get(Bill, bill_id)
        if not bill:
            raise NotFound("bill not found", details={"bill_id": bill_id})
        return self.email_statement(bill, trigger=trigger, actor=actor)

    def to_dict(self, c: CommunicationLog, *, numbers: dict[str, Any] | None = None) -> dict[str, Any]:
        numbers = numbers or {}
        return {"communication_id": c.communication_id, "account_id": c.account_id,
                "account_number": numbers.get(c.account_id),
                "customer_id": c.customer_id, "bill_id": c.bill_id,
                "channel": c.channel, "template": c.template, "recipient": c.recipient,
                "subject": c.subject, "attachment": c.attachment,
                "statement_pdf_url": f"/api/cms/v1/bills/{c.bill_id}/statement.pdf" if c.bill_id else None,
                "delivery_status": c.delivery_status, "trigger": c.trigger,
                "triggered_by": c.triggered_by,
                "sent_at": _utc(c.sent_at).isoformat() if c.sent_at else None,
                "delivered_at": _utc(c.delivered_at).isoformat() if c.delivered_at else None,
                "failure_reason": c.failure_reason,
                "created_at": _utc(c.created_at).isoformat()}

    def list(self, *, account_id: str | None = None, status: str | None = None,
             q: str | None = None, limit: int = 300) -> list[dict[str, Any]]:
        stmt = select(CommunicationLog)
        if account_id:
            stmt = stmt.where(CommunicationLog.account_id == account_id)
        if status:
            stmt = stmt.where(CommunicationLog.delivery_status == status)
        rows = list(self.session.scalars(
            stmt.order_by(CommunicationLog.created_at.desc()).limit(limit)))
        numbers = account_numbers(self.session, (r.account_id for r in rows))
        items = [self.to_dict(r, numbers=numbers) for r in rows]
        if q:
            needle = q.lower()
            items = [i for i in items if needle in " ".join(
                str(i.get(k) or "") for k in ("recipient", "subject", "account_number",
                                               "delivery_status", "attachment")).lower()]
        return items
