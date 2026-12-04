"""Surplus ledger and settlement refunds.

Two rules under test:

* Surplus is a real ledger (``SURPLUS``, liability, credit-first), not a column.
  It rises when a payment exceeds the outstanding balance and when a refund
  leaves the customer in credit.
* A refund is a settlement row - same table as the purchase, referencing it -
  and it posts back to principal.
"""
import pytest

from cms.core.errors import Conflict
from cms.services.authorisations import AuthorisationService, SettlementService
from cms.services.billing import BillingService
from cms.services.ledger import LedgerService


def _settle(session, account_id, amount, merchant="Store"):
    auth = AuthorisationService(session).authorise(
        account_id=account_id, amount_paise=amount, merchant_name=merchant)
    return SettlementService(session).settle(auth.authorisation_id)


def _books(session, account_id):
    return {b["ledger_code"]: b for b in LedgerService(session).books(account_id)}


def test_repayment_ledger_nets_to_zero_after_allocation(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 100_000)
    BillingService(session).run_statement(acc)
    BillingService(session).receive_repayment(acc, amount_paise=100_000)

    books = _books(session, acc)
    assert books["REPAYMENT"]["balance_paise"] == 0
    assert books["SURPLUS"]["balance_paise"] == 0


def test_refund_is_recorded_as_a_settlement_before_it_reaches_the_ledger(account, session):
    acc = account["account"].account_id
    original = _settle(session, acc, 500_000)
    before = LedgerService(session).balance(acc).total_outstanding_paise

    result = SettlementService(session).refund(original.settlement_id, reason="damaged")
    refund = result["refund"]

    assert refund.settlement_type == "REFUND"
    assert refund.refund_of_settlement_id == original.settlement_id
    assert refund.authorisation_id == original.authorisation_id
    assert refund.settlement_status == "POSTED"
    # the ledger moved only because a settlement was written
    assert LedgerService(session).balance(acc).total_outstanding_paise == before - 500_000

    entries = LedgerService(session).entries_of(result["voucher_id"])
    by_code = {e.ledger_code: e for e in entries}
    assert by_code["PRINCIPAL"].entry_direction == "C"
    assert by_code["MERCHANT_PAYABLE"].entry_direction == "D"


def test_refund_of_unpaid_purchase_reduces_principal_no_surplus(account, session):
    acc = account["account"].account_id
    original = _settle(session, acc, 800_000)
    _settle(session, acc, 300_000)  # another purchase keeps the balance positive

    SettlementService(session).refund(original.settlement_id, reason="return")
    balance = LedgerService(session).balance(acc)
    assert balance.total_outstanding_paise == 300_000
    assert balance.surplus_paise == 0


def test_refund_after_payment_becomes_surplus(account, session):
    acc = account["account"].account_id
    original = _settle(session, acc, 500_000)
    BillingService(session).run_statement(acc)
    BillingService(session).receive_repayment(acc, amount_paise=500_000)
    assert LedgerService(session).balance(acc).total_outstanding_paise == 0

    result = SettlementService(session).refund(original.settlement_id, reason="returned")
    balance = LedgerService(session).balance(acc)

    assert balance.total_outstanding_paise == 0
    assert balance.surplus_paise == 500_000
    assert result["surplus_paise"] == 500_000
    # the receivable never went negative
    assert LedgerService(session).receivable_balance(acc) == 0


def test_refund_cannot_exceed_the_settlement(account, session):
    acc = account["account"].account_id
    original = _settle(session, acc, 200_000)
    service = SettlementService(session)
    service.refund(original.settlement_id, amount_paise=150_000, reason="partial")

    with pytest.raises(Conflict) as exc:
        service.refund(original.settlement_id, amount_paise=100_000, reason="too much")
    assert exc.value.code == "INVALID_REFUND_AMOUNT"


def test_a_refund_is_not_itself_refundable(account, session):
    acc = account["account"].account_id
    original = _settle(session, acc, 200_000)
    service = SettlementService(session)
    refund = service.refund(original.settlement_id, reason="return")["refund"]

    with pytest.raises(Conflict) as exc:
        service.refund(refund.settlement_id, reason="again")
    assert exc.value.code == "NOT_REFUNDABLE"


def test_surplus_payout_drains_the_ledger(account, session):
    acc = account["account"].account_id
    original = _settle(session, acc, 300_000)
    BillingService(session).run_statement(acc)
    BillingService(session).receive_repayment(acc, amount_paise=300_000)
    SettlementService(session).refund(original.settlement_id, reason="returned")

    account_row = account["account"]
    LedgerService(session).payout_surplus(account=account_row, amount_paise=300_000,
                                          reason="NEFT to customer")
    balance = LedgerService(session).balance(acc)
    assert balance.surplus_paise == 0

    books = _books(session, acc)
    assert books["SURPLUS"]["debit_total_paise"] == 300_000
    assert books["BANK_CLEARING"]["credit_total_paise"] >= 300_000


def test_surplus_payout_cannot_exceed_the_balance(account, session):
    acc = account["account"].account_id
    with pytest.raises(Conflict) as exc:
        LedgerService(session).payout_surplus(account=account["account"],
                                              amount_paise=1_000, reason="test")
    assert exc.value.code == "SURPLUS_EXCEEDED"


def test_closure_is_blocked_by_surplus(account, session):
    from cms.services.accounts import AccountService

    acc = account["account"].account_id
    original = _settle(session, acc, 100_000)
    BillingService(session).run_statement(acc)
    BillingService(session).receive_repayment(acc, amount_paise=100_000)
    SettlementService(session).refund(original.settlement_id, reason="returned")

    blockers = AccountService(session).closure_blockers(acc)
    assert any(b["code"] == "SURPLUS_BALANCE" for b in blockers)


def test_every_voucher_still_balances_after_refunds(account, session):
    from sqlalchemy import select

    from cms.models import LedgerVoucher

    acc = account["account"].account_id
    original = _settle(session, acc, 400_000)
    BillingService(session).run_statement(acc)
    BillingService(session).receive_repayment(acc, amount_paise=400_000)
    SettlementService(session).refund(original.settlement_id, reason="returned")

    for voucher in session.scalars(select(LedgerVoucher)):
        assert voucher.total_debit_paise == voucher.total_credit_paise
