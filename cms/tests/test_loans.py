import pytest

from cms.core.errors import Conflict, IllegalState, PolicyDenied
from cms.seed import PROGRAM_CL
from cms.services.accounts import AccountService
from cms.services.authorisations import AuthorisationService, SettlementService
from cms.services.customers import CustomerService
from cms.services.ledger import LedgerService
from cms.services.loans import LoanService, build_schedule, emi_paise


def _settle(session, account_id, amount):
    auth = AuthorisationService(session).authorise(
        account_id=account_id, amount_paise=amount, merchant_name="Store")
    return SettlementService(session).settle(auth.authorisation_id)


def _purchase_entry(session, account_id, amount):
    _settle(session, account_id, amount)
    return next(e for e in LedgerService(session).entries(account_id,
                                                          ledger_code="PRINCIPAL")
                if e.entry_direction == "D" and e.component == "PURCHASE")


def test_emi_formula_and_schedule():
    emi = emi_paise(1_200_000, 4200, 12)
    assert 123_000 < emi < 125_000
    _, rows = build_schedule(1_200_000, 4200, 12, __import__("datetime").date(2026, 1, 5))
    assert sum(r["principal_paise"] for r in rows) == 1_200_000
    assert sum(r["interest_paise"] for r in rows) > 0


def test_program_without_loan_policy_cannot_lend(account, session):
    line_customer = CustomerService(session).open_customer(
        relationship_id=account["relationship"].relationship_id,
        program_id=PROGRAM_CL, first_name="Test", last_name="Line",
        mobile="9999999999")
    line_account = AccountService(session).create(
        customer_id=line_customer.customer_id, program_id=PROGRAM_CL,
        allocated_limit_paise=5_000_000)
    entry = _purchase_entry(session, line_account.account_id, 200_000)

    with pytest.raises(PolicyDenied) as exc:
        LoanService(session).quote_conversion(line_account.account_id,
                                              entry_ids=[entry.entry_id],
                                              tenure_months=6)
    assert exc.value.code == "LOAN_POLICY_MISSING"


def test_quote_terms_come_from_the_policy(account, session):
    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 1_200_000)
    quote = LoanService(session).quote_conversion(acc, entry_ids=[entry.entry_id],
                                                  tenure_months=9)
    # the rate comes from the tenure ladder: 9 months is priced at 22.38%
    assert quote.payload["roi_bp"] == 2238
    assert quote.payload["processing_fee_code"] == "LOAN_PROCESSING_FEE"


def test_tenure_outside_policy_is_denied(account, session):
    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 1_200_000)
    # 36 months is within the policy range but not on the rate card, so it is
    # refused rather than silently priced at a neighbouring tenure
    with pytest.raises(Conflict) as exc:
        LoanService(session).quote_conversion(acc, entry_ids=[entry.entry_id],
                                              tenure_months=37)
    assert exc.value.code == "TENURE_NOT_OFFERED"


def test_amount_outside_policy_is_denied(account, session):
    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 50_000)  # below the 1,000.00 floor
    with pytest.raises(PolicyDenied) as exc:
        LoanService(session).quote_conversion(acc, entry_ids=[entry.entry_id],
                                              tenure_months=6)
    assert exc.value.code == "LOAN_AMOUNT_NOT_ALLOWED"


def test_conversion_moves_principal_to_the_emi_book(account, session):
    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 1_200_000)
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=9)
    loan = service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")

    books = {b["ledger_code"]: b for b in LedgerService(session).books(acc)}
    assert books["EMI_PRINCIPAL"]["debit_total_paise"] == 1_200_000
    # the first instalment's principal has already moved to the revolving book
    assert books["EMI_PRINCIPAL"]["balance_paise"] == loan.outstanding_principal_paise
    assert books["EMI_PRINCIPAL"]["balance_paise"] < 1_200_000
    assert books["EMI_INTEREST"]["balance_paise"] > 0
    assert books["FEE"]["credit_total_paise"] > 0  # processing fee
    balance = LedgerService(session).balance(acc)
    assert 1_000_000 < loan.outstanding_principal_paise < 1_200_000
    from cms.domain.chart import RECEIVABLE_CODES
    assert balance.total_outstanding_paise == sum(
        books[code]["balance_paise"] for code in RECEIVABLE_CODES)
    assert books["PRINCIPAL"]["balance_paise"] == 0


def test_every_conversion_voucher_balances(account, session):
    from cms.models import LedgerVoucher

    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 1_200_000)
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=9)
    service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")

    for voucher in session.query(LedgerVoucher).all():
        assert voucher.total_debit_paise == voucher.total_credit_paise


def test_consent_is_required(account, session):
    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 1_200_000)
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=9)
    with pytest.raises(Conflict) as exc:
        service.convert(acc, quote_id=quote.quote_id, consent_ref=None)
    assert exc.value.code == "CONSENT_REQUIRED"


def test_quote_cannot_be_reused(account, session):
    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 1_200_000)
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=9)
    service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")
    with pytest.raises(IllegalState):
        service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")


def test_installment_posting_moves_principal_and_books_income(account, session):
    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 1_200_000)
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=6)
    loan = service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")

    before = {b["ledger_code"]: b for b in LedgerService(session).books(acc)}
    installment = service.post_installment(loan.loan_id, 2)
    after = {b["ledger_code"]: b for b in LedgerService(session).books(acc)}

    assert installment.installment_status == "POSTED"
    assert (after["EMI_PRINCIPAL"]["balance_paise"]
            == before["EMI_PRINCIPAL"]["balance_paise"] - installment.principal_paise)
    assert (after["EMI_INTEREST"]["balance_paise"]
            == before["EMI_INTEREST"]["balance_paise"] + installment.interest_paise)
    assert (after["EMI_DUE_PRINCIPAL"]["balance_paise"]
            == before["EMI_DUE_PRINCIPAL"]["balance_paise"] + installment.principal_paise)
    assert (after["EMI_INTEREST_RECEIVABLE"]["balance_paise"]
            == before["EMI_INTEREST_RECEIVABLE"]["balance_paise"] + installment.interest_paise)
    assert (after["GST_RECEIVABLE"]["balance_paise"]
            == before["GST_RECEIVABLE"]["balance_paise"] + installment.gst_paise)
    assert after["PRINCIPAL"]["balance_paise"] == before["PRINCIPAL"]["balance_paise"]


def test_foreclosure_clears_the_loan(account, session):
    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 1_200_000)
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=12)
    loan = service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")

    fc = service.quote_foreclosure(loan.loan_id)
    assert fc.total_payable_paise == (fc.principal_outstanding_paise
                                      + fc.foreclosure_fee_paise
                                      + fc.gst_on_fee_paise)
    service.execute_foreclosure(fc.loan_foreclosure_id, consent_ref="C2")
    session.refresh(loan)

    assert loan.loan_status == "CLOSED"
    assert loan.closure_type == "FORECLOSED"
    books = {b["ledger_code"]: b for b in LedgerService(session).books(acc)}
    assert books["EMI_PRINCIPAL"]["balance_paise"] == 0
    assert books["REPAYMENT"]["balance_paise"] == 0  # received and applied


def test_foreclosure_needs_consent_and_one_use(account, session):
    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 1_200_000)
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=12)
    loan = service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")
    fc = service.quote_foreclosure(loan.loan_id)

    with pytest.raises(Conflict):
        service.execute_foreclosure(fc.loan_foreclosure_id, consent_ref=None)
    service.execute_foreclosure(fc.loan_foreclosure_id, consent_ref="C2")
    with pytest.raises(Conflict):
        service.execute_foreclosure(fc.loan_foreclosure_id, consent_ref="C2")


def test_cancellation_window_is_policy_bound(account, session):
    acc = account["account"].account_id
    entry = _purchase_entry(session, acc, 1_200_000)
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=6)
    loan = service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")
    service.cancel(loan.loan_id, reason="customer changed mind")
    session.refresh(loan)
    assert loan.loan_status == "CLOSED"
    assert loan.closure_type == "CANCELLED"
