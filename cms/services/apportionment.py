"""Repayment apportionment.

When a repayment arrives it is applied according to the program's policy:

* ``PRIORITY_FIFO`` - clear all taxes across every open bill, oldest bill first,
  then all fees and charges, then EMI interest, EMI principal, cash principal and
  finally revolving principal.
* ``BILLING_CYCLE_FIFO`` - clear the oldest billing cycle completely (in the same
  component order) before touching the next cycle.

Both are the same seven-component order; the difference is whether the outer loop
is the component or the cycle.

Every application is written to ``repayment_apportionment``: which bill, which
billing cycle, which component, which receivable ledger, and exactly how much.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import Conflict, NotFound
from cms.core.ids import new
from cms.domain.enums import LedgerEvent, PolicyCategory
from cms.models import (Account, Bill, RepaymentApportionment)
from cms.services import breakdown
from cms.services.ledger import LedgerService, Line
from cms.services.limits import LimitsService
from cms.services.policy import PolicyEngine

POLICY_CODE = "REPAYMENT_APPORTIONMENT"
STRATEGIES = ("PRIORITY_FIFO", "BILLING_CYCLE_FIFO")


@dataclass
class Application:
    bill_id: str
    billing_cycle_id: str | None
    component: str
    ledger_code: str
    amount_paise: int


class ApportionmentService:
    def __init__(self, session: Session):
        self.session = session
        self.ledger = LedgerService(session)
        self.limits = LimitsService(session)
        self.policies = PolicyEngine(session)

    # -- policy ------------------------------------------------------------
    def strategy(self, account: Account) -> tuple[str, tuple[tuple[str, ...], ...]]:
        policy = self.policies.optional(account.program_id, POLICY_CODE,
                                        category=PolicyCategory.REPAYMENT.value)
        if not policy:
            # A repayment must never be refused for want of configuration; the
            # statutory order is the safe default and is recorded as such.
            return "PRIORITY_FIFO_DEFAULT", breakdown.DEFAULT_TIERS

        strategy = policy.rules.get("strategy", "PRIORITY_FIFO")
        if strategy not in STRATEGIES:
            raise Conflict(f"unknown apportionment strategy {strategy!r}",
                           code="BAD_APPORTIONMENT_POLICY",
                           details={"strategy": strategy})
        raw_tiers = policy.rules.get("order") or [list(t) for t in breakdown.DEFAULT_TIERS]
        for tier in raw_tiers:
            for comp in tier:
                if comp not in breakdown.COMPONENTS:
                    raise Conflict(f"unknown apportionment component {comp!r}",
                                   code="BAD_APPORTIONMENT_POLICY",
                                   details={"component": comp})
        tiers = tuple(tuple(tier) for tier in raw_tiers)
        return strategy, tiers

    # -- plan --------------------------------------------------------------
    def plan(self, account_id: str, amount_paise: int) -> list[Application]:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        if amount_paise <= 0:
            raise Conflict("apportionment amount must be positive",
                           code="INVALID_AMOUNT")

        strategy, tiers = self.strategy(account)
        bills = breakdown.unpaid_bills(self.session, account.account_id)
        if not bills:
            return []

        remaining_by_bill = {
            bill.bill_id: breakdown.bill_breakdown(self.session, bill) for bill in bills
        }
        cycle_of = {bill.bill_id: bill.billing_cycle_id for bill in bills}
        remaining = amount_paise
        out: list[Application] = []

        def take(bill_id: str, component: str) -> None:
            nonlocal remaining
            if remaining <= 0:
                return
            available = remaining_by_bill[bill_id].get(component, 0)
            if available <= 0:
                return
            applied = min(available, remaining)
            remaining_by_bill[bill_id][component] = available - applied
            remaining -= applied
            out.append(Application(bill_id, cycle_of.get(bill_id), component,
                                   breakdown.LEDGER_OF_COMPONENT.get(component,
                                                                     "PRINCIPAL"),
                                   applied))

        if strategy.startswith("PRIORITY"):
            for tier in tiers:
                for bill in bills:
                    if remaining <= 0:
                        break
                    for component in tier:
                        take(bill.bill_id, component)
        else:  # BILLING_CYCLE_FIFO
            for bill in bills:
                if remaining <= 0:
                    break
                for tier in tiers:
                    if remaining <= 0:
                        break
                    for component in tier:
                        take(bill.bill_id, component)
        return out

    # -- execution ---------------------------------------------------------
    def allocate(self, account: Account, amount_paise: int, *,
                 repayment_voucher_id: str | None = None,
                 operation_id: str | None = None) -> dict:
        strategy, _ = self.strategy(account)
        applications = self.plan(account.account_id, amount_paise)
        if not applications:
            return {"allocations": [], "apportionment": [], "allocated_paise": 0,
                    "unallocated_paise": amount_paise, "strategy": strategy}

        # One voucher per bill keeps the billing attribution exact: the voucher is
        # marked as billed, so billed outstanding falls with the payment.
        by_bill: dict[str, list[Application]] = {}
        for application in applications:
            by_bill.setdefault(application.bill_id, []).append(application)

        recorded: list[dict] = []
        billed: list[dict] = []
        sequence = 0
        for bill_id, entries in by_bill.items():
            bill = self.session.get(Bill, bill_id)
            total = sum(e.amount_paise for e in entries)
            lines = [Line("REPAYMENT", "D", total, component="PAYMENT")]
            for entry in entries:
                lines.append(Line(entry.ledger_code, "C", entry.amount_paise,
                                  component=_component_label(entry.component)))
            voucher = self.ledger.post_voucher(
                account=account, event_type=LedgerEvent.REPAYMENT_ALLOCATION.value,
                lines=lines,
                narrative=f"repayment applied to bill {bill.bill_number}",
                source_type="BILL", source_id=bill_id,
                operation_id=operation_id, bill_id=bill_id)
            self.ledger.set_billed(voucher.voucher_id, bill_id)

            bill.amount_paid_paise += total
            left = sum(breakdown.bill_breakdown(self.session, bill).values())
            from cms.core import clock
            was_overdue = (
                bill.bill_status in ("OVERDUE", "OVERDUE_MINIMUM_PAID", "OVERDUE_TOTAL_PAID")
                or (clock.today() > bill.payment_due_date)
            )
            if left <= 0:
                bill.bill_status = "OVERDUE_TOTAL_PAID" if was_overdue else "TOTAL_PAID"
            elif bill.amount_paid_paise >= bill.minimum_amount_due_paise:
                bill.bill_status = "OVERDUE_MINIMUM_PAID" if was_overdue else "MINIMUM_PAID"
            else:
                bill.bill_status = "OVERDUE" if was_overdue else "UNPAID"
            billed.append({"bill_id": bill_id, "applied_paise": total,
                           "voucher_id": voucher.voucher_id,
                           "bill_status": bill.bill_status})

            for entry in entries:
                sequence += 1
                record = RepaymentApportionment(
                    apportionment_id=new("apportionment"),
                    account_id=account.account_id,
                    repayment_voucher_id=repayment_voucher_id or voucher.voucher_id,
                    allocation_voucher_id=voucher.voucher_id, bill_id=bill_id,
                    billing_cycle_id=entry.billing_cycle_id,
                    component=entry.component, ledger_code=entry.ledger_code,
                    amount_paise=entry.amount_paise, sequence_no=sequence,
                    strategy=strategy,
                    applied_at=datetime.now(timezone.utc))
                self.session.add(record)
                recorded.append({"bill_id": bill_id,
                                 "billing_cycle_id": entry.billing_cycle_id,
                                 "component": entry.component,
                                 "ledger_code": entry.ledger_code,
                                 "amount_paise": entry.amount_paise,
                                 "sequence_no": sequence})

        allocated = sum(a.amount_paise for a in applications)
        cash_allocated = sum(a.amount_paise for a in applications
                             if a.component == "cash_principal")
        non_cash_allocated = allocated - cash_allocated
        if cash_allocated > 0:
            self.limits.release_used(account.account_id, cash_allocated, bucket="CASH")
        if non_cash_allocated > 0:
            self.limits.release_used(account.account_id, non_cash_allocated, bucket="OVERALL")
        self.session.flush()
        return {"allocations": billed, "apportionment": recorded,
                "allocated_paise": allocated,
                "unallocated_paise": amount_paise - allocated,
                "strategy": strategy}

    # -- reads -------------------------------------------------------------
    def for_account(self, account_id: str, *, limit: int = 200):
        return list(self.session.scalars(
            select(RepaymentApportionment)
            .where(RepaymentApportionment.account_id == account_id)
            .order_by(RepaymentApportionment.applied_at.desc(),
                      RepaymentApportionment.sequence_no)
            .limit(limit)))

    def by_repayment(self, repayment_voucher_id: str):
        return list(self.session.scalars(
            select(RepaymentApportionment)
            .where(RepaymentApportionment.repayment_voucher_id == repayment_voucher_id)
            .order_by(RepaymentApportionment.sequence_no)))


#: How each component is labelled on the ledger entry that pays it off. The label
#: is what `bill_breakdown` uses to reduce the right component.
_LABEL = {"gst": "TAX", "fee": "FEE", "charge": "CHARGE", "emi_interest": "INTEREST",
          "emi_principal": "EMI", "cash_principal": "PURCHASE",
          "principal": "PURCHASE"}


def _component_label(component: str) -> str:
    return _LABEL.get(component, "PURCHASE")
