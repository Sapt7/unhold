"""Loan programs and interest day counts."""
from datetime import date

import pytest

from cms.core.errors import Conflict
from cms.services.loans import LoanService, build_schedule, period_days
from cms.seed import PROGRAM_PL


def test_thirty_360_counts_every_month_as_thirty_days():
    assert period_days(date(2026, 1, 31), date(2026, 2, 28), "THIRTY_360") == (30, 360)
    assert period_days(date(2026, 1, 1), date(2026, 1, 31), "THIRTY_360") == (30, 360)


def test_actual_methods_count_real_days():
    assert period_days(date(2026, 1, 31), date(2026, 2, 28), "ACTUAL_365") == (28, 365)
    assert period_days(date(2026, 1, 31), date(2026, 2, 28), "ACTUAL_360") == (28, 360)
    assert period_days(date(2026, 1, 31), date(2026, 2, 28), "ACTUAL_ACTUAL")[0] == 28


def test_interest_differs_by_day_count():
    common = dict(principal_paise=1_200_000, annual_rate_bp=4200, tenure_months=12,
                  first_emi_date=date(2026, 2, 28), gst_bp=0,
                  start_date=date(2026, 1, 31))
    _, thirty = build_schedule(day_count="THIRTY_360", **common)
    _, actual365 = build_schedule(day_count="ACTUAL_365", **common)
    _, actual360 = build_schedule(day_count="ACTUAL_360", **common)

    # a 28-day February costs less than thirty days at the same rate
    assert thirty[0]["interest_paise"] > actual365[0]["interest_paise"]
    # a 360-day basis charges more than a 365-day basis
    assert actual360[0]["interest_paise"] > actual365[0]["interest_paise"]
    assert thirty[0]["days"] == 30 and actual365[0]["days"] == 28


def test_schedule_amortises_to_zero():
    _, rows = build_schedule(1_000_000, 3600, 24, date(2026, 2, 1), 1800,
                             "ACTUAL_365", start_date=date(2026, 1, 1))
    assert sum(r["principal_paise"] for r in rows) == 1_000_000
    assert rows[-1]["due_date"] > rows[0]["due_date"]


def _loan_account(session, account):
    from cms.services.accounts import AccountService
    from cms.services.customers import CustomerService

    customer = CustomerService(session).open_customer(
        relationship_id=account["relationship"].relationship_id,
        program_id=PROGRAM_PL, first_name="Loan", last_name="Customer",
        mobile="9888888888")
    return AccountService(session).create(
        customer_id=customer.customer_id, program_id=PROGRAM_PL,
        allocated_limit_paise=50_000_000)


def test_disbursement_is_only_for_loan_programs(account, session):
    with pytest.raises(Conflict) as exc:
        LoanService(session).disburse(account["account"].account_id,
                                      principal_paise=1_000_000, tenure_months=12)
    assert exc.value.code == "NOT_A_LOAN_PROGRAM"


def test_disbursement_books_the_loan_and_the_cash(account, session):
    from cms.services.ledger import LedgerService

    loan_account = _loan_account(session, account)
    loan = LoanService(session).disburse(loan_account.account_id,
                                         principal_paise=2_000_000, tenure_months=12)

    assert loan.loan_origin == "LOAN_PROGRAM"
    assert loan.outstanding_principal_paise == 2_000_000
    books = {b["ledger_code"]: b for b in
             LedgerService(session).books(loan_account.account_id, include_system=True)}
    assert books["EMI_PRINCIPAL"]["balance_paise"] == 2_000_000
    assert books["BANK_CLEARING"]["balance_paise"] == -2_000_000
    limits = LedgerService(session).limits.get(loan_account.account_id)
    assert limits.account_used_limit == 2_000_000


def test_loan_program_instalment_does_not_touch_the_emi_hold(account, session):
    from cms.services.ledger import LedgerService

    loan_account = _loan_account(session, account)
    service = LoanService(session)
    loan = service.disburse(loan_account.account_id, principal_paise=1_200_000,
                            tenure_months=6)
    before = LedgerService(session).limits.get(loan_account.account_id)
    service.post_installment(loan.loan_id, 1)
    after = LedgerService(session).limits.get(loan_account.account_id)

    assert after.account_hold_emi == before.account_hold_emi == 0


def test_loan_policy_is_required_on_a_loan_program(account, session):
    from cms.models import Policy

    loan_account = _loan_account(session, account)
    policy = session.query(Policy).filter_by(program_id=PROGRAM_PL,
                                             policy_code="LOAN_STANDARD").one()
    assert policy.rules["day_count"] == "ACTUAL_365"


def test_card_bill_carries_every_asset_component(account, session):
    """A bill for a card loan shows principal, EMI principal, fees, interest, GST."""
    from cms.services.authorisations import AuthorisationService, SettlementService
    from cms.services.billing import BillingService
    from cms.services.fees import FeeService
    from cms.services.ledger import LedgerService

    acc = account["account"].account_id
    auth = AuthorisationService(session).authorise(account_id=acc,
                                                   amount_paise=1_200_000)
    settlement = SettlementService(session).settle(auth.authorisation_id)
    FeeService(session).charge(acc, fee_code="JOINING_FEE")

    entry = next(e for e in LedgerService(session).entries(acc, ledger_code="PRINCIPAL")
                 if e.component == "PURCHASE")
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=6)
    service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")

    bill = BillingService(session).run_statement(acc)
    assert bill.emi_principal_paise > 0
    assert bill.interest_paise > 0
    assert bill.taxes_paise > 0
    assert bill.fees_paise > 0
    # Only matured instalment 1 principal is billed (unmatured EMI_PRINCIPAL stays deferred)
    assert bill.cycle_due_paise > 0
    assert 0 < bill.emi_principal_paise < 1_200_000


def test_rate_comes_from_the_tenure_ladder(account, session):
    from cms.models import Policy
    from cms.seed import PROGRAM_PL

    policy = session.query(Policy).filter_by(program_id=PROGRAM_PL,
                                             policy_code="LOAN_STANDARD").one()
    service = LoanService(session)
    ladder = {row["months"]: row["apr_bp"] for row in policy.rules["tenures"]}

    assert set(ladder) == set(range(3, 49, 3))
    assert len(ladder) == 16
    for months, apr in ladder.items():
        assert service.rate_for(policy, months, PROGRAM_PL) == apr
    # longer tenures are cheaper
    assert ladder[3] > ladder[24] > ladder[48]


def test_a_tenure_off_the_rate_card_is_refused(account, session):
    from cms.models import Policy
    from cms.seed import PROGRAM_PL

    policy = session.query(Policy).filter_by(program_id=PROGRAM_PL,
                                             policy_code="LOAN_STANDARD").one()
    with pytest.raises(Conflict) as exc:
        LoanService(session).rate_for(policy, 7, PROGRAM_PL)
    assert exc.value.code == "TENURE_NOT_OFFERED"
    assert exc.value.details["min"] == 3 and exc.value.details["max"] == 48


def test_rate_falls_back_to_the_financial_charge_apr(account, session):
    from cms.models import Policy
    from cms.seed import PROGRAM_CC

    loan_policy = session.query(Policy).filter_by(program_id=PROGRAM_CC,
                                                  policy_code="LOAN_STANDARD").one()
    loan_policy.rules = {"min_tenure_months": 3, "max_tenure_months": 24,
                         "min_amount_paise": 100000, "max_amount_paise": 50000000,
                         "processing_fee_code": "LOAN_PROCESSING_FEE"}
    session.flush()

    service = LoanService(session)
    assert service.finance_charge_apr(PROGRAM_CC) == 2400
    assert service.rate_for(loan_policy, 12, PROGRAM_CC) == 2400


def test_foreclosure_respects_the_policy_flag(account, session):
    from cms.core.errors import PolicyDenied
    from cms.models import Policy
    from cms.seed import PROGRAM_CC

    acc = account["account"].account_id
    from cms.services.authorisations import AuthorisationService, SettlementService
    from cms.services.ledger import LedgerService

    auth = AuthorisationService(session).authorise(account_id=acc,
                                                   amount_paise=1_200_000)
    SettlementService(session).settle(auth.authorisation_id)
    entry = next(e for e in LedgerService(session).entries(acc, ledger_code="PRINCIPAL")
                 if e.component == "PURCHASE")
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=6)
    loan = service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")

    policy = session.query(Policy).filter_by(program_id=PROGRAM_CC,
                                             policy_code="LOAN_STANDARD").one()
    policy.rules = {**policy.rules, "foreclosable": False}
    session.flush()

    with pytest.raises(PolicyDenied) as exc:
        service.quote_foreclosure(loan.loan_id)
    assert exc.value.code == "LOAN_NOT_FORECLOSURE"


def test_cancellation_respects_the_policy_flag(account, session):
    from cms.core.errors import PolicyDenied
    from cms.models import Policy
    from cms.seed import PROGRAM_CC
    from cms.services.authorisations import AuthorisationService, SettlementService
    from cms.services.ledger import LedgerService

    acc = account["account"].account_id
    auth = AuthorisationService(session).authorise(account_id=acc,
                                                   amount_paise=1_200_000)
    SettlementService(session).settle(auth.authorisation_id)
    entry = next(e for e in LedgerService(session).entries(acc, ledger_code="PRINCIPAL")
                 if e.component == "PURCHASE")
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=6)
    loan = service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")

    policy = session.query(Policy).filter_by(program_id=PROGRAM_CC,
                                             policy_code="LOAN_STANDARD").one()
    policy.rules = {**policy.rules, "cancellable": False}
    session.flush()

    with pytest.raises(PolicyDenied) as exc:
        service.cancel(loan.loan_id, reason="changed mind")
    assert exc.value.code == "LOAN_NOT_CANCELLATION"
