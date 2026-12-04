"""Day type resolution.

A business date has exactly one day type, which decides which job list runs.
Resolution reads the published statement calendars and the bills that fall due on
the date.

Precedence when several apply: a billing cycle end wins, because that is the only
date on which a statement must be generated; then the grace-expiry date, then the
payment due date. The evidence is stored on the day run, so an operator can see
why a date was classified the way it was.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import Conflict
from cms.domain.enums import DayType
from cms.models import Account, Bill, Program
from cms.services.cycles import CycleService


class DayTypeService:
    def __init__(self, session: Session):
        self.session = session

    def resolve(self, business_date: date, *,
                account_ids: list[str] | None = None) -> tuple[str, dict]:
        from cms.services import breakdown

        stmt = select(Account).where(
            Account.account_lifecycle.in_(("ACTIVE", "DELINQUENT", "NPA")))
        if account_ids is not None:
            stmt = stmt.where(Account.account_id.in_(account_ids))
        accounts = list(self.session.scalars(stmt))

        cycle_accounts = []
        for account in accounts:
            try:
                cycle = CycleService(self.session).current(account, on=business_date)
            except Conflict:
                continue
            if cycle.period_end == business_date and cycle.cycle_status == "OPEN":
                cycle_accounts.append(account.account_id)

        bill_stmt = select(Bill).where(Bill.bill_status.in_(
            ["UNPAID", "MINIMUM_PAID", "OVERDUE", "OVERDUE_MINIMUM_PAID",
             "CARRY_FORWARD", "GENERATED", "PARTIALLY_PAID"]))
        if account_ids is not None:
            bill_stmt = bill_stmt.where(Bill.account_id.in_(account_ids))
        unpaid = [b for b in self.session.scalars(bill_stmt)
                  if sum(breakdown.bill_breakdown(self.session, b).values()) > 0
                  and b.amount_paid_paise < b.minimum_amount_due_paise]

        due_today = [b for b in unpaid if b.payment_due_date == business_date]
        grace = {p.program_id: p.grace_days
                 for p in self.session.scalars(select(Program))}
        real_due_today = [
            b for b in unpaid
            if _plus_days(b.payment_due_date, grace.get(b.program_id, 0)) == business_date
            and (grace.get(b.program_id, 0) > 0 or b.payment_due_date == business_date)]

        evidence = {
            "cycle_end_accounts": cycle_accounts[:20],
            "cycle_end_count": len(cycle_accounts),
            "payment_due_bills": [b.bill_id for b in due_today][:20],
            "payment_due_count": len(due_today),
            "real_due_bills": [b.bill_id for b in real_due_today][:20],
            "real_due_count": len(real_due_today),
        }

        if cycle_accounts:
            return DayType.BILLING_CYCLE_END.value, evidence
        if real_due_today:
            return DayType.REAL_DUE_DATE.value, evidence
        if due_today:
            return DayType.PAYMENT_DUE_DATE.value, evidence
        return DayType.NORMAL.value, evidence


def _plus_days(value: date, days: int) -> date:
    from datetime import timedelta

    return value + timedelta(days=days)
