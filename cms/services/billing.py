"""Bill management on top of the ledger.

A statement is a snapshot: it reads the unbilled receivable entries, fixes them to
a bill, and never recomputes. `billed` vs `unbilled` therefore comes from the
entries themselves - there is no second balance to drift.

Repayment is two vouchers, deliberately:

1. **Receipt** - debit bank clearing, credit the customer's credit balance
   (``REPAYMENT``). Money has arrived but has not been applied.
2. **Allocation** - debit the credit balance, credit the receivable, oldest bill
   first. Anything beyond the outstanding amount stays unallocated, i.e. a real
   credit balance, rather than driving the receivable negative.
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core import clock
from cms.core.errors import Conflict, IllegalState, NotFound
from cms.core.ids import new
from cms.core.money import pct_of
from cms.domain.chart import LedgerCode
from cms.domain.enums import LedgerEvent
from cms.models import Account, Bill, BillLine, LedgerEntry, Program
from cms.services.cycles import CycleService
from cms.services.ledger import LedgerService, Line
from cms.services.limits import LimitsService
from cms.services.policy import PolicyEngine


class BillingService:
    def __init__(self, session: Session):
        self.session = session
        self.ledger = LedgerService(session)
        self.limits = LimitsService(session)
        self.policies = PolicyEngine(session)

    # -- reads -------------------------------------------------------------
    def get(self, bill_id: str) -> Bill:
        bill = self.session.get(Bill, bill_id)
        if not bill:
            raise NotFound("bill not found", details={"bill_id": bill_id})
        return bill

    def list_bills(self, account_id: str, *, limit: int = 24) -> list[Bill]:
        return list(self.session.scalars(
            select(Bill).where(Bill.account_id == account_id)
            .order_by(Bill.statement_date.desc()).limit(limit)))

    def current(self, account_id: str) -> Bill | None:
        return self.session.scalar(
            select(Bill).where(Bill.account_id == account_id,
                               Bill.is_current.is_(True))
            .order_by(Bill.statement_date.desc()))

    # -- statement ---------------------------------------------------------
    def run_statement(self, account_id: str, *, as_of: date | None = None) -> Bill:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        if account.account_status in ("USER_CLOSED", "WRITE_OFF_CLOSED", "FRAUD_CLOSED"):
            raise IllegalState("cannot bill a closed account",
                               details={"account_status": account.account_status})

        cycles = CycleService(self.session)
        cycle = cycles.select_date(account, as_of)
        statement_date = cycle.period_end
        entries = [e for e in self.session.scalars(
            select(LedgerEntry).where(
                LedgerEntry.account_id == account_id,
                LedgerEntry.ledger_code != LedgerCode.EMI_PRINCIPAL.value,
                LedgerEntry.is_billed.is_(False),
                LedgerEntry.due_amount_paise != 0,
                (LedgerEntry.billing_cycle_id == cycle.billing_cycle_id)
                | (LedgerEntry.value_date <= statement_date)).order_by(LedgerEntry.posted_at))]
        if not entries:
            raise Conflict("no unbilled entries for this cycle",
                           code="NOTHING_TO_BILL",
                           details={"account_id": account_id,
                                    "billing_cycle_id": cycle.billing_cycle_id})

        program = self.session.get(Program, account.program_id)
        previous_unpaid = self._previous_unpaid(account_id)

        # TAD is the previous unpaid balance plus the sum of due amounts for the
        # transactions in this cycle. MAD is computed from that total.
        cycle_due = sum(e.due_amount_paise for e in entries)
        # Payments are the PAYMENT component only: a credit in the EMI book is a
        # principal reclassification, not money received.
        payments = sum(abs(e.due_amount_paise) for e in entries
                       if e.due_amount_paise < 0 and e.component == "PAYMENT")
        # Statement buckets come from the business component, not the ledger
        # code: a fee's receivable line is still PRINCIPAL in the ledger.
        by_component: dict[str, int] = {}
        for entry in entries:
            if entry.due_amount_paise > 0:
                key = entry.component or "ADJUSTMENT"
                by_component[key] = by_component.get(key, 0) + entry.due_amount_paise

        tad = max(0, previous_unpaid + cycle_due)
        mad = self._minimum_due(account, program, tad)

        prior = self.list_bills(account_id, limit=1)
        bill = Bill(
            bill_id=new("bill"), account_id=account_id, program_id=account.program_id,
            bill_type=account.bill_type,
            bill_number=(prior[0].bill_number + 1) if prior else 1,
            billing_cycle_id=cycle.billing_cycle_id,
            cycle_due_paise=cycle_due,
            billing_period_start=cycle.period_start,
            billing_period_end=statement_date, statement_date=statement_date,
            payment_due_date=statement_date + timedelta(days=account.interest_free_days),
            previous_balance_paise=previous_unpaid,
            purchases_paise=by_component.get("PURCHASE", 0),
            principal_paise=by_component.get("PURCHASE", 0),
            emi_principal_paise=by_component.get("EMI", 0),
            fees_paise=by_component.get("FEE", 0) + by_component.get("CHARGE", 0),
            interest_paise=by_component.get("INTEREST", 0),
            taxes_paise=by_component.get("TAX", 0),
            payments_credits_paise=payments,
            total_amount_due_paise=tad,
            minimum_amount_due_paise=mad,
            bill_status="TOTAL_PAID" if tad <= 0 else "UNPAID", is_current=True)
        for old in self.session.scalars(
                select(Bill).where(Bill.account_id == account_id, Bill.is_current.is_(True))):
            old.is_current = False
            if old.bill_status not in ("TOTAL_PAID", "OVERDUE_TOTAL_PAID", "PAID"):
                old.bill_status = "CARRY_FORWARD"
        self.session.add(bill)
        self.session.flush()

        for entry in entries:
            entry.is_billed = True
            entry.bill_id = bill.bill_id
            if entry.billing_cycle_id is None:
                entry.billing_cycle_id = cycle.billing_cycle_id
            self.session.add(BillLine(
                bill_line_id=new("bill_line"), bill_id=bill.bill_id,
                entry_id=entry.entry_id, bill_component=entry.component or "ADJUSTMENT",
                description=entry.narrative or entry.transaction_code,
                amount_paise=entry.due_amount_paise))

        cycles.close(cycle, bill_id=bill.bill_id, as_of=statement_date)

        account.last_statement_date = statement_date
        account.next_statement_date = cycles.next_date(account)
        self.session.flush()

        from cms.models import (AccountLimits, Card, Client, Customer,
                                CustomerAddress, CustomerOvd, Loan)
        from cms.services import statements
        from cms.services.events import EventService

        customer = self.session.get(Customer, account.customer_id)
        client = self.session.get(Client, account.client_id)
        sibling_ids = ([c.customer_id for c in self.session.scalars(
            select(Customer).where(Customer.relationship_id == customer.relationship_id))]
            if customer else [])
        addresses = list(self.session.scalars(
            select(CustomerAddress).where(CustomerAddress.customer_id.in_(sibling_ids)))) if sibling_ids else []
        ovds = list(self.session.scalars(
            select(CustomerOvd).where(CustomerOvd.customer_id.in_(sibling_ids)))) if sibling_ids else []
        limits = self.session.scalar(
            select(AccountLimits).where(AccountLimits.account_id == account_id))
        cards = list(self.session.scalars(
            select(Card).where(Card.account_id == account_id)))
        loans = list(self.session.scalars(
            select(Loan).where(Loan.account_id == account_id)))
        bill.statement_pdf_path = str(statements.build(
            bill, entries, account=account, customer=customer,
            program=program, client=client,
            addresses=addresses, ovds=ovds, limits=limits,
            cards=cards, loans=loans))
        EventService(self.session).emit(
            "bill.generated",
            dedupe_key=f"bill.generated:{bill.bill_id}",
            account_id=account_id,
            payload={"bill_id": bill.bill_id, "bill_number": bill.bill_number,
                     "statement_date": statement_date.isoformat(),
                     "payment_due_date": bill.payment_due_date.isoformat(),
                     "total_amount_due_paise": tad, "minimum_amount_due_paise": mad})
        self.session.flush()
        from cms.services.communications import CommunicationService
        CommunicationService(self.session).email_statement(bill)
        return bill

    def _previous_unpaid(self, account_id: str) -> int:
        from cms.services import breakdown

        bills = list(self.session.scalars(
            select(Bill).where(Bill.account_id == account_id,
                               Bill.bill_status.in_(["UNPAID", "MINIMUM_PAID", "OVERDUE",
                                                     "OVERDUE_MINIMUM_PAID", "CARRY_FORWARD",
                                                     "GENERATED", "PARTIALLY_PAID"]))))
        return sum(sum(breakdown.bill_breakdown(self.session, b).values()) for b in bills)

    def _minimum_due(self, account: Account, program: Program, tad: int) -> int:
        if account.bill_type in ("TAD_ONLY", "TAD_WITH_LOAN_OPTION"):
            return tad
        policy = self.policies.optional(program.program_id, "BILL_MINIMUM_DUE")
        if policy:
            rule = policy.rules.get("minimum_due", {})
            computed = max(pct_of(tad, int(rule.get("percentage_bp", 500)), 10000),
                           int(rule.get("floor_paise", 20000)))
            if rule.get("max_percentage_of_tad_bp") is not None:
                computed = min(computed,
                               pct_of(tad, int(rule["max_percentage_of_tad_bp"]), 10000))
            return min(computed, tad)
        return min(max(pct_of(tad, 500, 10000), 20000), tad)

    # -- repayment ---------------------------------------------------------
    def receive_repayment(self, account_id: str, *, amount_paise: int,
                          channel: str = "PG", external_ref: str | None = None,
                          operation_id: str | None = None,
                          allocate: bool = True) -> dict:
        if amount_paise <= 0:
            raise Conflict("repayment amount must be positive", code="INVALID_AMOUNT")
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})

        receipt = self.ledger.post_voucher(
            account=account, event_type=LedgerEvent.REPAYMENT_RECEIPT.value,
            lines=[
                Line(LedgerCode.BANK_CLEARING.value, "D", amount_paise,
                     component="PAYMENT"),
                Line(LedgerCode.REPAYMENT.value, "C", amount_paise,
                     component="PAYMENT"),
            ],
            narrative=f"repayment received via {channel}",
            source_type="REPAYMENT", source_id=None, operation_id=operation_id)

        result = {"receipt_voucher_id": receipt.voucher_id,
                  "amount_paise": amount_paise, "allocations": [],
                  "unallocated_paise": amount_paise}
        if allocate:
            result = {**result, **self.allocate(
                account, amount_paise, repayment_voucher_id=receipt.voucher_id,
                operation_id=operation_id)}

        account.last_payment_date = clock.today()
        account.last_payment_paise = amount_paise
        from cms.services.events import EventService
        EventService(self.session).emit(
            "payment.received",
            dedupe_key=f"payment.received:{receipt.voucher_id}",
            account_id=account_id,
            payload={"receipt_voucher_id": receipt.voucher_id,
                     "amount_paise": amount_paise, "channel": channel,
                     "allocated_paise": result.get("allocated_paise", 0),
                     "surplus_paise": result.get("surplus_paise", 0)})
        self.session.flush()
        return result

    def allocate(self, account: Account, amount_paise: int, *,
                 repayment_voucher_id: str | None = None,
                 operation_id: str | None = None) -> dict:
        """Apply the credit balance using the program's apportionment policy.

        After all open bills are cleared, any remainder is applied against
        unbilled CASH_PRINCIPAL and PRINCIPAL before sweeping true overpayments
        into SURPLUS.
        """
        from cms.services.apportionment import ApportionmentService
        from sqlalchemy import func

        result = ApportionmentService(self.session).allocate(
            account, amount_paise, repayment_voucher_id=repayment_voucher_id,
            operation_id=operation_id)

        remaining = result["unallocated_paise"]
        if remaining > 0:
            # Apply against unbilled receivables in statutory order before sweeping to SURPLUS
            unbilled_order = (
                (LedgerCode.GST_RECEIVABLE.value, "OVERALL"),
                (LedgerCode.FEE_RECEIVABLE.value, "OVERALL"),
                (LedgerCode.CHARGE_RECEIVABLE.value, "OVERALL"),
                (LedgerCode.EMI_INTEREST_RECEIVABLE.value, "OVERALL"),
                (LedgerCode.EMI_DUE_PRINCIPAL.value, "OVERALL"),
                (LedgerCode.CASH_PRINCIPAL.value, "CASH"),
                (LedgerCode.PRINCIPAL.value, "OVERALL"),
            )
            for code, bucket in unbilled_order:
                if remaining <= 0:
                    break
                unbilled = int(self.session.scalar(
                    select(func.coalesce(func.sum(LedgerEntry.due_amount_paise), 0))
                    .where(LedgerEntry.account_id == account.account_id,
                           LedgerEntry.ledger_code == code,
                           LedgerEntry.is_billed.is_(False))) or 0)
                if unbilled <= 0:
                    continue
                applied = min(remaining, unbilled)
                self.ledger.post_voucher(
                    account=account, event_type=LedgerEvent.REPAYMENT_ALLOCATION.value,
                    lines=[
                        Line(LedgerCode.REPAYMENT.value, "D", applied, component="PAYMENT"),
                        Line(code, "C", applied, component="PAYMENT"),
                    ],
                    narrative=f"repayment applied to unbilled {code.lower().replace('_', ' ')}",
                    source_type="REPAYMENT", source_id=repayment_voucher_id,
                    operation_id=operation_id)
                self.limits.release_used(account.account_id, applied, bucket=bucket)
                result["allocated_paise"] = result.get("allocated_paise", 0) + applied
                remaining -= applied
            result["unallocated_paise"] = remaining

        surplus_paise = 0
        if remaining > 0:
            # Everything owed is settled; the rest is money the bank holds for the
            # customer. Move it out of the in-transit credit balance into SURPLUS.
            surplus_paise = self.ledger.move_excess_to_surplus(
                account=account, reason="overpayment beyond outstanding",
                operation_id=operation_id)
            if surplus_paise == 0:
                self.ledger.post_voucher(
                    account=account, event_type=LedgerEvent.SURPLUS_TRANSFER.value,
                    lines=[
                        Line(LedgerCode.REPAYMENT.value, "D", remaining,
                             component="SURPLUS"),
                        Line(LedgerCode.SURPLUS.value, "C", remaining,
                             component="SURPLUS"),
                    ],
                    narrative="surplus recognised: unallocated overpayment",
                    source_type="SURPLUS", source_id=None,
                    operation_id=operation_id)
                surplus_paise = remaining
                self.limits.sync_surplus(account.account_id,
                                         self.ledger.surplus(account.account_id))
            result["unallocated_paise"] = 0

        result["surplus_paise"] = surplus_paise
        self.session.flush()
        return result

    # -- ageing ------------------------------------------------------------
    def overdue_bills(self, as_of: date) -> list[Bill]:
        return list(self.session.scalars(
            select(Bill).where(
                Bill.payment_due_date < as_of,
                Bill.bill_status.in_(["UNPAID", "MINIMUM_PAID", "OVERDUE",
                                      "OVERDUE_MINIMUM_PAID", "CARRY_FORWARD",
                                      "GENERATED", "PARTIALLY_PAID"]))))

    def mark_overdue(self, as_of: date) -> int:
        from cms.services import breakdown

        bills = self.overdue_bills(as_of)
        count = 0
        for bill in bills:
            unpaid = sum(breakdown.bill_breakdown(self.session, bill).values())
            if unpaid <= 0:
                continue
            if bill.amount_paid_paise < bill.minimum_amount_due_paise:
                if bill.bill_status != "OVERDUE":
                    bill.bill_status = "OVERDUE"
                    count += 1
            elif bill.bill_status == "MINIMUM_PAID":
                bill.bill_status = "OVERDUE_MINIMUM_PAID"
                count += 1
        self.session.flush()
        return count

