import pytest

from cms.core.errors import Conflict
from cms.services.accounts import AccountService
from cms.services.authorisations import AuthorisationService, SettlementService
from cms.services.billing import BillingService
from cms.services.ledger import LedgerService


def _settle(session, account_id, amount, merchant="Store"):
    auth = AuthorisationService(session).authorise(
        account_id=account_id, amount_paise=amount, merchant_name=merchant)
    return SettlementService(session).settle(auth.authorisation_id)


def test_statement_bills_the_receivable(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 2_000_000)
    _settle(session, acc, 500_000)

    assert LedgerService(session).balance(acc).unbilled_outstanding_paise == 2_500_000
    bill = BillingService(session).run_statement(acc)

    assert bill.total_amount_due_paise == 2_500_000
    assert bill.minimum_amount_due_paise == 125_000
    balance = LedgerService(session).balance(acc)
    assert balance.billed_outstanding_paise == 2_500_000
    assert balance.unbilled_outstanding_paise == 0


def test_statement_components_come_from_entry_classification(account, session):
    from cms.services.fees import FeeService

    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    FeeService(session).charge(acc, fee_code="JOINING_FEE")

    bill = BillingService(session).run_statement(acc)
    assert bill.purchases_paise == 1_000_000
    assert bill.fees_paise == 50_000        # the fee line only
    assert bill.taxes_paise == 9_000        # GST posted as its own receivable line
    assert bill.total_amount_due_paise == 1_059_000


def test_repayment_is_receipt_then_allocation(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    bill = BillingService(session).run_statement(acc)

    result = BillingService(session).receive_repayment(acc, amount_paise=400_000)
    assert result["receipt_voucher_id"]
    assert result["allocated_paise"] == 400_000
    assert result["allocations"][0]["bill_id"] == bill.bill_id

    books = {b["ledger_code"]: b for b in LedgerService(session).books(acc)}
    # money came in, then was applied: the liability nets to zero
    assert books["REPAYMENT"]["debit_total_paise"] == 400_000
    assert books["REPAYMENT"]["credit_total_paise"] == 400_000
    assert books["BANK_CLEARING"]["debit_total_paise"] == 400_000

    session.refresh(bill)
    balance = LedgerService(session).balance(acc)
    assert bill.amount_paid_paise == 400_000
    assert balance.billed_outstanding_paise == 600_000
    assert balance.total_outstanding_paise == 600_000


def test_overpayment_moves_to_the_surplus_ledger(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 100_000)
    BillingService(session).run_statement(acc)

    result = BillingService(session).receive_repayment(acc, amount_paise=150_000)
    assert result["unallocated_paise"] == 0
    assert result["surplus_paise"] == 50_000

    balance = LedgerService(session).balance(acc)
    assert balance.total_outstanding_paise == 0
    assert balance.surplus_paise == 50_000
    # nothing is left in the in-transit credit balance
    assert balance.unallocated_repayment_paise == 0

    books = {b["ledger_code"]: b for b in LedgerService(session).books(acc)}
    assert books["SURPLUS"]["account_class"] == "LIABILITY"
    assert books["SURPLUS"]["normal_side"] == "C"
    assert books["SURPLUS"]["credit_total_paise"] == 50_000


def test_billed_tracks_bills_by_construction(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    bill = BillingService(session).run_statement(acc)
    BillingService(session).receive_repayment(acc, amount_paise=250_000)

    session.refresh(bill)
    balance = LedgerService(session).balance(acc)
    assert balance.billed_outstanding_paise == (
        bill.total_amount_due_paise - bill.amount_paid_paise)


def test_nothing_to_bill_is_an_error(account, session):
    with pytest.raises(Conflict) as exc:
        BillingService(session).run_statement(account["account"].account_id)
    assert exc.value.code == "NOTHING_TO_BILL"


def test_due_date_uses_interest_free_days(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 100_000)
    bill = BillingService(session).run_statement(acc)
    assert (bill.payment_due_date - bill.statement_date).days == 20


def test_closure_blocked_by_outstanding_then_cleared(account, session):
    acc = account["account"].account_id
    service = AccountService(session)
    _settle(session, acc, 500_000)
    BillingService(session).run_statement(acc)

    assert any(b["code"] == "OUTSTANDING_BALANCE"
               for b in service.closure_blockers(acc))
    with pytest.raises(Conflict) as exc:
        service.close(acc, reason="test", actor="ops")
    assert exc.value.code == "CLOSURE_PRECONDITIONS_NOT_MET"

    BillingService(session).receive_repayment(acc, amount_paise=500_000)
    assert service.closure_blockers(acc) == []
    account_row = service.close(acc, reason="customer request", actor="ops")
    assert account_row.account_status == "USER_CLOSED"


def test_open_authorisation_blocks_closure(account, session):
    acc = account["account"].account_id
    AuthorisationService(session).authorise(account_id=acc, amount_paise=100_000)
    blockers = AccountService(session).closure_blockers(acc)
    assert any(b["code"] == "PENDING_AUTHORISATION" for b in blockers)
