"""Billing cycles.

A cycle is a **policy on the program**: the client publishes the list of dates on
which statements may be generated, and each account consumes them in order. There
is no computed "billing day" - if a date is not on the list, it is not a cycle.

A running cycle is still a row (period start/end, status, bill), because the
period has to be attached to transactions as they post. Its end date always comes
from the configured list.
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cms.core import clock
from cms.core.errors import Conflict
from cms.core.ids import new
from cms.domain.enums import PolicyCategory
from cms.models import Account, BillingCycle, Policy
from cms.services.policy import PolicyEngine

POLICY_CODE = "BILLING_CYCLE"


class CycleService:
    def __init__(self, session: Session):
        self.session = session
        self.policies = PolicyEngine(session)

    # -- configuration -----------------------------------------------------
    def policy(self, program_id: str) -> Policy:
        return self.policies.get(program_id, POLICY_CODE,
                                 category=PolicyCategory.BILLING_CYCLE)

    def cycle_dates(self, program_id: str) -> list[date]:
        policy = self.policy(program_id)
        return sorted(date.fromisoformat(d) for d in policy.rules["cycle_dates"])

    # -- running cycle -----------------------------------------------------
    def current(self, account: Account, *, on: date | None = None) -> BillingCycle:
        """The open cycle that covers ``on`` (default: the effective system date).

        The cycle a transaction is stamped with is what decides which statement
        bills it, so this must follow the value date, not the wall clock.
        """
        on = on or clock.today()
        cycle = self.session.scalar(
            select(BillingCycle).where(BillingCycle.account_id == account.account_id,
                                       BillingCycle.cycle_status == "OPEN")
            .order_by(BillingCycle.cycle_number.desc()))
        # An open cycle only serves value dates it covers. A date beyond its end
        # means the book has moved on, so the next cycle is opened rather than
        # silently attributing a later transaction to an earlier statement.
        if cycle and cycle.period_start <= on <= cycle.period_end:
            return cycle
        if cycle and on < cycle.period_start:
            return cycle

        dates = self.cycle_dates(account.program_id)
        last = self.session.scalar(
            select(BillingCycle).where(BillingCycle.account_id == account.account_id)
            .order_by(BillingCycle.cycle_number.desc()))
        lower = last.period_end if last else account.account_open_date - timedelta(days=1)
        # the first configured date that has not passed on or before the value date
        candidates = [d for d in dates if d > lower and d >= on]
        if not candidates:
            candidates = [d for d in dates if d > lower]
        if not candidates:
            raise Conflict("no further billing cycle is configured for this program",
                           code="CYCLE_CALENDAR_EXHAUSTED",
                           details={"program_id": account.program_id,
                                    "last_cycle_date": lower.isoformat()})

        cycle = BillingCycle(
            billing_cycle_id=new("cycle"), account_id=account.account_id,
            program_id=account.program_id,
            cycle_number=(last.cycle_number + 1) if last else 1,
            period_start=(last.period_end + timedelta(days=1)) if last
            else account.account_open_date,
            period_end=candidates[0], cycle_status="OPEN")
        self.session.add(cycle)
        self.session.flush()
        return cycle

    def select_date(self, account: Account, as_of: date | None) -> BillingCycle:
        """Pick the cycle to bill. The date must be on the program's calendar."""
        cycle = self.current(account)
        if as_of is None:
            return cycle

        dates = self.cycle_dates(account.program_id)
        if as_of not in dates:
            raise Conflict(
                "that date is not a configured billing cycle for this program",
                code="INVALID_CYCLE_DATE",
                details={"requested": as_of.isoformat(),
                         "configured": [d.isoformat() for d in dates]})
        if as_of < cycle.period_start:
            raise Conflict(
                "billing cycle date precedes the open period",
                code="CYCLE_DATE_IN_PAST",
                details={"requested": as_of.isoformat(),
                         "period_start": cycle.period_start.isoformat()})
        # The client may pick a later date than the next one; the period simply
        # runs longer and the skipped dates are never used.
        if as_of != cycle.period_end:
            cycle.period_end = as_of
            self.session.flush()
        return cycle

    def close(self, cycle: BillingCycle, *, bill_id: str, as_of: date) -> BillingCycle:
        cycle.cycle_status = "BILLED"
        cycle.bill_id = bill_id
        self.session.flush()
        return cycle

    def next_date(self, account: Account) -> date | None:
        dates = self.cycle_dates(account.program_id)
        last = self.session.scalar(
            select(func.max(BillingCycle.period_end)).where(
                BillingCycle.account_id == account.account_id,
                BillingCycle.cycle_status == "BILLED"))
        lower = last or (account.account_open_date - timedelta(days=1))
        upcoming = [d for d in dates if d > lower]
        return upcoming[0] if upcoming else None

    # -- calendar view -----------------------------------------------------
    def calendar(self, account: Account) -> list[dict]:
        """The program's published dates, annotated for this account.

        BILLED dates are spent, NEXT is the date the open period ends, and
        AVAILABLE dates are later dates the client may choose instead.
        """
        dates = self.cycle_dates(account.program_id)
        billed = {
            row.period_end: row.bill_id
            for row in self.session.scalars(
                select(BillingCycle).where(
                    BillingCycle.account_id == account.account_id,
                    BillingCycle.cycle_status == "BILLED"))
        }
        upcoming = self.next_date(account)
        out = []
        for d in dates:
            if d < account.account_open_date:
                continue
            if d in billed:
                out.append({"date": d, "status": "BILLED", "bill_id": billed[d]})
            elif upcoming and d == upcoming:
                out.append({"date": d, "status": "NEXT"})
            elif upcoming and d > upcoming:
                out.append({"date": d, "status": "AVAILABLE"})
        return out

    def list(self, account_id: str, *, limit: int = 36) -> list[BillingCycle]:
        return list(self.session.scalars(
            select(BillingCycle).where(BillingCycle.account_id == account_id)
            .order_by(BillingCycle.cycle_number.desc()).limit(limit)))

    def open_count(self, account_id: str) -> int:
        return self.session.scalar(
            select(func.count()).where(BillingCycle.account_id == account_id,
                                       BillingCycle.cycle_status == "OPEN")) or 0
