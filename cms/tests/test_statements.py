"""Statement model: currency columns, due amounts, billing cycles, PDF.

The due amount is the load-bearing field. Its sum over the ledger is the total
outstanding, and a statement is the sum of due amounts of one cycle's
transactions.
"""
import pytest

from cms.core.errors import Conflict
from cms.models import BillLine, BillingCycle, LedgerEntry
from cms.services.authorisations import AuthorisationService, SettlementService
from cms.services.billing import BillingService
from cms.services.ledger import LedgerService


def _settle(session, account_id, amount, merchant="Store"):
    auth = AuthorisationService(session).authorise(
        account_id=account_id, amount_paise=amount, merchant_name=merchant)
    return SettlementService(session).settle(auth.authorisation_id)


def test_every_entry_carries_currency_amount_and_due(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)

    entry = LedgerService(session).entries(acc, ledger_code="PRINCIPAL")[0]
    assert entry.transaction_currency == "INR"
    assert entry.transaction_amount_paise == 1_000_000
    assert entry.billing_currency == "INR"
    assert entry.billing_amount_paise == 1_000_000
    assert entry.due_amount_paise == 1_000_000
    assert entry.transaction_date == entry.value_date
    assert entry.transaction_type == "PRINCIPAL"
    assert entry.transaction_code == "PURCHASE"


def test_due_sum_is_the_outstanding_balance(account, session):
    from cms.services.fees import FeeService

    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    FeeService(session).charge(acc, fee_code="JOINING_FEE")

    ledger = LedgerService(session)
    due_sum = sum(e.due_amount_paise for e in
                  session.query(LedgerEntry).filter_by(account_id=acc))
    assert due_sum == ledger.balance(acc).total_outstanding_paise == 1_059_000

    # income and system accounts contribute nothing to the due
    for code in ("FEE", "GST_CGST", "MERCHANT_PAYABLE"):
        entries = ledger.entries(acc, ledger_code=code)
        assert all(e.due_amount_paise == 0 for e in entries)


def test_payment_credit_reduces_due(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    bill = BillingService(session).run_statement(acc)
    BillingService(session).receive_repayment(acc, amount_paise=400_000)

    credit = [e for e in LedgerService(session).entries(acc, ledger_code="PRINCIPAL")
              if e.entry_direction == "C"][0]
    assert credit.due_amount_paise == -400_000
    assert LedgerService(session).balance(acc).total_outstanding_paise == 600_000
    session.refresh(bill)
    assert bill.amount_paid_paise == 400_000


def test_authorisation_and_settlement_carry_the_columns(account, session):
    acc = account["account"].account_id
    auth = AuthorisationService(session).authorise(account_id=acc, amount_paise=500_000)
    assert auth.transaction_currency == "INR"
    assert auth.billing_amount_paise == 500_000
    assert auth.due_amount_paise == 0  # nothing is owed until it settles

    settlement = SettlementService(session).settle(auth.authorisation_id)
    assert settlement.due_amount_paise == 500_000
    assert settlement.billing_amount_paise == 500_000
    assert settlement.transaction_currency == "INR"


def test_transactions_are_stamped_with_the_open_cycle(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 100_000)

    cycle = session.query(BillingCycle).filter_by(account_id=acc, cycle_status="OPEN").one()
    entry = LedgerService(session).entries(acc, ledger_code="PRINCIPAL")[0]
    assert entry.billing_cycle_id == cycle.billing_cycle_id
    assert entry.bill_id is None  # not billed yet


def test_bill_picks_exactly_its_cycle(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 100_000)
    first = BillingService(session).run_statement(acc)
    assert first.cycle_due_paise == 100_000

    _settle(session, acc, 250_000)
    second = BillingService(session).run_statement(acc)

    assert second.billing_cycle_id != first.billing_cycle_id
    assert second.cycle_due_paise == 250_000
    # previous unpaid carries into TAD, but the cycle sum is its own figure
    assert second.total_amount_due_paise == 350_000

    first_entries = session.query(LedgerEntry).filter_by(bill_id=first.bill_id).all()
    second_entries = session.query(LedgerEntry).filter_by(bill_id=second.bill_id).all()
    assert sum(e.due_amount_paise for e in first_entries) == 100_000
    assert sum(e.due_amount_paise for e in second_entries) == 250_000


def test_closed_cycle_is_billed_and_a_new_one_opens(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 100_000)
    bill = BillingService(session).run_statement(acc)

    cycle = session.query(BillingCycle).filter_by(
        billing_cycle_id=bill.billing_cycle_id).one()
    assert cycle.cycle_status == "BILLED"
    assert cycle.bill_id == bill.bill_id
    assert cycle.period_start <= cycle.period_end

    _settle(session, acc, 50_000)
    open_cycles = session.query(BillingCycle).filter_by(
        account_id=acc, cycle_status="OPEN").all()
    assert len(open_cycles) == 1
    assert open_cycles[0].cycle_number == 2


def test_every_cycle_transaction_appears_on_the_statement(account, session):
    from cms.services.fees import FeeService

    acc = account["account"].account_id
    _settle(session, acc, 100_000)
    _settle(session, acc, 200_000)
    FeeService(session).charge(acc, fee_code="JOINING_FEE")

    bill = BillingService(session).run_statement(acc)
    lines = session.query(BillLine).filter_by(bill_id=bill.bill_id).all()
    entries = session.query(LedgerEntry).filter_by(bill_id=bill.bill_id).all()

    assert len(lines) == len(entries)
    assert sum(line.amount_paise for line in lines) == bill.cycle_due_paise
    assert bill.cycle_due_paise == 359_000  # 3,000 of spend + 590 fee with GST


def test_statement_pdf_is_generated(account, session, tmp_path):
    from pathlib import Path

    acc = account["account"].account_id
    _settle(session, acc, 100_000)
    bill = BillingService(session).run_statement(acc)

    assert bill.statement_pdf_path
    path = Path(bill.statement_pdf_path)
    assert path.exists()
    assert path.read_bytes().startswith(b"%PDF")
    assert path.stat().st_size > 1_500


def test_nothing_to_bill_for_a_clean_cycle(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 100_000)
    BillingService(session).run_statement(acc)
    with pytest.raises(Conflict) as exc:
        BillingService(session).run_statement(acc)
    assert exc.value.code == "NOTHING_TO_BILL"


def test_cycle_dates_come_from_the_program_policy(account, session):
    from cms.services.cycles import CycleService

    service = CycleService(session)
    dates = service.cycle_dates(account["account"].program_id)
    assert dates == sorted(dates)
    assert len(dates) > 12

    calendar = service.calendar(account["account"])
    assert all(item["status"] in ("BILLED", "NEXT", "AVAILABLE") for item in calendar)
    assert any(item["status"] == "NEXT" for item in calendar)


def test_a_date_outside_the_calendar_is_refused(account, session):
    from datetime import date, timedelta

    from cms.services.cycles import CycleService

    configured = set(CycleService(session).cycle_dates(
        account["account"].program_id))
    candidate = next(d for d in (date.today() + timedelta(days=n) for n in range(1, 40))
                     if d not in configured)
    with pytest.raises(Conflict) as exc:
        BillingService(session).run_statement(account["account"].account_id,
                                              as_of=candidate)
    assert exc.value.code == "INVALID_CYCLE_DATE"


def test_program_without_a_calendar_cannot_bill(account, session):
    from sqlalchemy import select

    from cms.models import Policy
    from cms.seed import PROGRAM_CC

    policy = session.scalar(select(Policy).where(
        Policy.program_id == PROGRAM_CC, Policy.policy_code == "BILLING_CYCLE"))
    session.delete(policy)
    session.flush()

    _settle(session, account["account"].account_id, 100_000)
    with pytest.raises(Exception) as exc:
        BillingService(session).run_statement(account["account"].account_id)
    assert "BILLING_CYCLE" in str(exc.value) or "not configured" in str(exc.value)


def test_client_can_pick_a_later_date_and_the_period_extends(account, session):
    from cms.services.cycles import CycleService

    dates = CycleService(session).cycle_dates(account["account"].program_id)
    first, second = dates[-3], dates[-2]
    _settle(session, account["account"].account_id, 100_000)
    bill = BillingService(session).run_statement(
        account["account"].account_id, as_of=second)
    assert bill.statement_date == second
    assert bill.billing_period_end == second


def test_calendar_policy_is_validated():
    from cms.core.errors import ValidationFailed
    from cms.services.policy import validate_rules

    validate_rules("BILLING_CYCLE", {"cycle_dates": ["2026-01-05", "2026-02-05"]})

    for bad in ({"cycle_dates": []},
                {"cycle_dates": ["2026-02-05", "2026-01-05"]},
                {"cycle_dates": ["2026-01-05", "2026-01-05"]},
                {"cycle_dates": ["not-a-date"]}):
        with pytest.raises(ValidationFailed):
            validate_rules("BILLING_CYCLE", bad)
