"""Repayment apportionment.

Two strategies share one component order; the tests pin both, plus the audit
table that records exactly what each repayment paid off.
"""
from datetime import date

import pytest

from cms.core.errors import ValidationFailed
from cms.models import RepaymentApportionment
from cms.seed import PROGRAM_CC, PROGRAM_CL
from cms.services.apportionment import ApportionmentService
from cms.services.authorisations import AuthorisationService, SettlementService
from cms.services.billing import BillingService
from cms.services.customers import CustomerService
from cms.services.fees import FeeService
from cms.services.loans import LoanService
from cms.services.policy import validate_rules


def _settle(session, account_id, amount, channel="ECOM", merchant="Store"):
    auth = AuthorisationService(session).authorise(
        account_id=account_id, amount_paise=amount, channel=channel,
        merchant_name=merchant)
    return SettlementService(session).settle(auth.authorisation_id)


def _rich_bill(session, account):
    """A bill holding every component: principal, EMI, cash principal, fees,
    charges and GST."""
    from cms.services.ledger import LedgerService

    acc = account["account"].account_id
    _settle(session, acc, 200_000, merchant="Apple Store")
    purchase = next(e for e in LedgerService(session).entries(acc, ledger_code="PRINCIPAL")
                    if e.component == "PURCHASE"
                    and e.transaction_amount_paise == 200_000)

    FeeService(session).charge(acc, fee_code="JOINING_FEE")
    FeeService(session).charge(acc, fee_code="FOREIGN_CURRENCY_MARKUP",
                               base_amount_paise=200_000)
    quote = LoanService(session).quote_conversion(acc, entry_ids=[purchase.entry_id],
                                                  tenure_months=9)
    LoanService(session).convert(acc, quote_id=quote.quote_id, consent_ref="C1")
    _settle(session, acc, 150_000, merchant="Grocery Store")
    _settle(session, acc, 100_000, channel="ATM", merchant="ATM withdrawal")

    BillingService(session).run_statement(acc)
    return acc, purchase


def test_plan_follows_the_policy_order(account, session):
    acc, _ = _rich_bill(session, account)
    plan = ApportionmentService(session).plan(acc, 50_000_000)  # more than owed

    order = [p.component for p in plan]
    # taxes first, then fees and charges, then interest, EMI principal, cash
    # principal and finally revolving principal
    assert order[0] == "gst"
    assert order.index("fee") < order.index("emi_interest")
    assert order.index("charge") < order.index("emi_interest")
    assert order.index("emi_interest") < order.index("emi_principal")
    assert order.index("emi_principal") < order.index("cash_principal")
    assert order.index("cash_principal") < order.index("principal")
    assert sum(p.amount_paise for p in plan) == sum(
        sum(__import__("cms.services.breakdown", fromlist=["bill_breakdown"])
            .bill_breakdown(session, b).values()) for b in
        __import__("cms.services.breakdown", fromlist=["unpaid_bills"])
        .unpaid_bills(session, acc))


def test_taxes_clear_before_principal(account, session):
    acc, _ = _rich_bill(session, account)
    plan = ApportionmentService(session).plan(acc, 100)

    assert len(plan) == 1
    assert plan[0].component == "gst"
    assert plan[0].ledger_code == "GST_RECEIVABLE"
    assert plan[0].amount_paise == 100


def test_priority_strategy_clears_a_component_across_bills(account, session):
    """FIFO within a component: the older bill's GST goes before the newer bill's."""
    acc = account["account"].account_id
    _settle(session, acc, 100_000)
    FeeService(session).charge(acc, fee_code="JOINING_FEE")
    first = BillingService(session).run_statement(acc)

    _settle(session, acc, 200_000)
    FeeService(session).charge(acc, fee_code="JOINING_FEE")
    second = BillingService(session).run_statement(acc)

    plan = ApportionmentService(session).plan(acc, 45_000)  # 90 GST + 500 fee each
    # every bill's GST is cleared before any fee: the tier spans bills
    assert [p.component for p in plan] == ["gst", "gst", "fee"]
    assert [p.bill_id for p in plan][:2] == [first.bill_id, second.bill_id]
    # and within a tier the older bill is first
    assert plan[0].bill_id == first.bill_id


def test_billing_cycle_strategy_clears_the_oldest_bill_first(account, session):
    """The credit-line program is configured BILLING_CYCLE_FIFO in the seed."""
    from cms.services.accounts import AccountService

    acc = account["account"].account_id
    relationship = account["relationship"]
    line_customer = CustomerService(session).open_customer(
        relationship_id=relationship.relationship_id, program_id=PROGRAM_CL,
        first_name="Test", last_name="Line", mobile="9999999999")
    line_account = AccountService(session).create(
        customer_id=line_customer.customer_id, program_id=PROGRAM_CL,
        allocated_limit_paise=5_000_000,
        open_date=date.today() - __import__("datetime").timedelta(days=180))

    _settle(session, line_account.account_id, 100_000)
    FeeService(session).charge(line_account.account_id, fee_code="JOINING_FEE")
    first = BillingService(session).run_statement(line_account.account_id)

    _settle(session, line_account.account_id, 200_000)
    FeeService(session).charge(line_account.account_id, fee_code="JOINING_FEE")
    second = BillingService(session).run_statement(line_account.account_id)

    service = ApportionmentService(session)
    strategy, _ = service.strategy(line_account)
    assert strategy == "BILLING_CYCLE_FIFO"

    # 600.00 stays inside the oldest cycle: 90 GST, 500 fee, 10 principal
    plan = service.plan(line_account.account_id, 60_000)
    assert {p.bill_id for p in plan} == {first.bill_id}
    assert [p.component for p in plan] == ["gst", "fee", "principal"]
    assert sum(p.amount_paise for p in plan) == 60_000


def test_apportionment_table_records_every_line(account, session):
    acc, _ = _rich_bill(session, account)
    result = BillingService(session).receive_repayment(acc, amount_paise=300_000)

    rows = session.query(RepaymentApportionment).filter_by(account_id=acc).all()
    assert len(rows) == len(result["apportionment"])
    assert sum(r.amount_paise for r in rows) == result["allocated_paise"] == 300_000
    from cms.domain.chart import RECEIVABLE_CODES
    assert {r.ledger_code for r in rows} <= set(RECEIVABLE_CODES)
    assert {r.component for r in rows} <= {"gst", "fee", "charge", "emi_interest",
                                          "emi_principal", "cash_principal",
                                          "principal"}
    assert all(r.repayment_voucher_id == result["receipt_voucher_id"] for r in rows)
    assert [r.sequence_no for r in rows] == list(range(1, len(rows) + 1))


def test_apportionment_reduces_billed_outstanding(account, session):
    acc, _ = _rich_bill(session, account)
    before = __import__("cms.services.ledger", fromlist=["LedgerService"]) \
        .LedgerService(session).balance(acc).billed_outstanding_paise
    BillingService(session).receive_repayment(acc, amount_paise=250_000)
    after = __import__("cms.services.ledger", fromlist=["LedgerService"]) \
        .LedgerService(session).balance(acc).billed_outstanding_paise
    assert after == before - 250_000


def test_cash_advance_has_its_own_receivable(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 100_000, channel="ATM", merchant="ATM")

    books = {b["ledger_code"]: b for b in
             __import__("cms.services.ledger", fromlist=["LedgerService"])
             .LedgerService(session).books(acc)}
    assert books["CASH_PRINCIPAL"]["balance_paise"] == 100_000
    assert books["PRINCIPAL"]["balance_paise"] == 0


def test_policy_switch_changes_the_order(account, session):
    from cms.models import Policy

    policy = session.query(Policy).filter_by(
        program_id=PROGRAM_CC, policy_code="REPAYMENT_APPORTIONMENT").one()
    policy.rules = {"strategy": "PRIORITY_FIFO",
                    "order": [["principal"], ["gst"]]}
    session.flush()

    acc, _ = _rich_bill(session, account)
    plan = ApportionmentService(session).plan(acc, 100)
    assert plan[0].component == "principal"


def test_apportionment_policy_is_validated():
    validate_rules("REPAYMENT", {"strategy": "PRIORITY_FIFO"})
    validate_rules("REPAYMENT", {"strategy": "BILLING_CYCLE_FIFO",
                                 "order": [["gst"], ["fee", "charge"]]})
    with pytest.raises(ValidationFailed):
        validate_rules("REPAYMENT", {"strategy": "LIFO"})
    with pytest.raises(ValidationFailed):
        validate_rules("REPAYMENT", {"strategy": "PRIORITY_FIFO",
                                     "order": [["gst"], ["nonsense"]]})
