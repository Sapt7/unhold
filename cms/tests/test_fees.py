import pytest

from cms.core.errors import NotFound, PolicyDenied, ValidationFailed
from cms.seed import PROGRAM_CC, PROGRAM_CL
from cms.services.authorisations import AuthorisationService, SettlementService
from cms.services.fees import FeeService
from cms.services.ledger import LedgerService
from cms.services.waivers import WaiverService


def _settle(session, account_id, amount):
    auth = AuthorisationService(session).authorise(
        account_id=account_id, amount_paise=amount, merchant_name="Store")
    return SettlementService(session).settle(auth.authorisation_id)


def test_all_ten_fee_types_are_attachable(account, session):
    policies = FeeService(session).available_fees(PROGRAM_CC)
    codes = {p.policy_code for p in policies}
    assert {"FOREIGN_CURRENCY_MARKUP", "CONVENIENCE_FEE", "LOAN_PROCESSING_FEE",
            "LOAN_FORECLOSURE_FEE", "LOAN_CANCELLATION_FEE", "CARD_REPLACEMENT_FEE",
            "LATE_PAYMENT_CHARGE", "FINANCIAL_CHARGE", "JOINING_FEE",
            "ANNUAL_MEMBERSHIP_FEE"} == codes == {p.policy_code for p in policies}


def test_lpc_is_slab_only():
    rules = {"fee_type": "LATE_PAYMENT_CHARGE", "fee_method": "FLAT",
             "flat_amount_paise": 100}
    with pytest.raises(ValidationFailed) as exc:
        from cms.services.policy import validate_rules

        validate_rules("FEE", rules)
    assert "SLAB" in str(exc.value.details["allowed_methods"])


def test_financial_charge_is_percentage_only():
    from cms.services.policy import validate_rules

    with pytest.raises(ValidationFailed) as exc:
        validate_rules("FEE", {"fee_type": "FINANCIAL_CHARGE",
                               "fee_method": "SLAB", "slabs": [{"upto_paise": None}]})
    assert exc.value.code == "FEE_METHOD_NOT_ALLOWED"


def test_configurable_fee_accepts_three_methods():
    from cms.services.policy import validate_rules

    for rules in ({"fee_type": "FOREIGN_CURRENCY_MARKUP", "fee_method": "FLAT",
                   "flat_amount_paise": 100},
                  {"fee_type": "FOREIGN_CURRENCY_MARKUP", "fee_method": "PERCENTAGE",
                   "percentage_bp": 350},
                  {"fee_type": "FOREIGN_CURRENCY_MARKUP", "fee_method": "SLAB",
                   "slabs": [{"upto_paise": 1000, "amount_paise": 50}]}):
        validate_rules("FEE", rules)


def test_fee_posts_income_and_tax_and_receivable(account, session):
    acc = account["account"].account_id
    charge = FeeService(session).charge(acc, fee_code="ANNUAL_MEMBERSHIP_FEE")

    assert charge.fee_amount_paise == 99_900
    assert charge.gst_paise == 17_982
    assert charge.cgst_paise + charge.sgst_paise == charge.gst_paise
    assert charge.igst_paise == 0
    assert charge.total_amount_paise == 117_882

    books = {b["ledger_code"]: b for b in LedgerService(session).books(acc)}
    assert books["FEE"]["credit_total_paise"] == 99_900
    assert books["GST_CGST"]["credit_total_paise"] == 8_991
    assert books["GST_SGST"]["credit_total_paise"] == 8_991
    assert books["FEE_RECEIVABLE"]["debit_total_paise"] == 99_900
    assert books["GST_RECEIVABLE"]["debit_total_paise"] == 17_982
    assert books["PRINCIPAL"]["debit_total_paise"] == 0
    assert LedgerService(session).balance(acc).total_outstanding_paise == 117_882


def test_gst_split_follows_client_mode():
    from cms.services.fees import split_gst

    intra = split_gst(1001, "INTRA")
    assert intra == {"CGST": 500, "SGST": 501, "IGST": 0}
    inter = split_gst(1001, "INTER")
    assert inter == {"CGST": 0, "SGST": 0, "IGST": 1001}


def test_slab_fee_selects_the_band(account, session):
    acc = account["account"].account_id
    service = FeeService(session)
    assert service.charge(acc, fee_code="LATE_PAYMENT_CHARGE",
                          base_amount_paise=100_000).fee_amount_paise == 10_000
    assert service.charge(acc, fee_code="LATE_PAYMENT_CHARGE",
                          base_amount_paise=1_500_000).fee_amount_paise == 35_000
    assert service.charge(acc, fee_code="LATE_PAYMENT_CHARGE",
                          base_amount_paise=9_000_000).fee_amount_paise == 75_000


def test_percentage_fee_respects_cap(account, session):
    acc = account["account"].account_id
    charge = FeeService(session).charge(acc, fee_code="CONVENIENCE_FEE",
                                        base_amount_paise=10_000_000)
    assert charge.fee_amount_paise == 50_000  # capped at 500.00


def test_unknown_fee_has_no_policy(account, session):
    with pytest.raises(NotFound) as exc:
        FeeService(session).charge(account["account"].account_id, fee_code="NOPE")
    assert "not configured" in exc.value.message


def test_fee_waiver_uses_program_policy(account, session):
    acc = account["account"].account_id
    charge = FeeService(session).charge(acc, fee_code="JOINING_FEE")
    waiver = WaiverService(session).waive_fee(
        charge.fee_charge_id, reason="goodwill", approved_by="approver.one",
        approval_ref="APR-1")

    assert waiver.policy_code == "WAIVER_FEE"
    assert waiver.waived_amount_paise == 50_000
    assert waiver.gst_paise == 9_000
    assert LedgerService(session).balance(acc).total_outstanding_paise == 0

    books = {b["ledger_code"]: b for b in LedgerService(session).books(acc)}
    assert books["FEE"]["balance_paise"] == 0           # income reversed
    assert books["GST_CGST"]["balance_paise"] == 0     # tax reversed


def test_waiver_above_policy_cap_is_denied(account, session):
    acc = account["account"].account_id
    # 2% of 1,00,000 = 2,000.00 fee + GST = 2,360.00, above the 2,000.00 cap
    charge = FeeService(session).charge(acc, fee_code="LOAN_PROCESSING_FEE",
                                        base_amount_paise=10_000_000)
    service = WaiverService(session)
    eligibility = service.eligibility(acc, waiver_type="FEE",
                                      amount_paise=charge.total_amount_paise,
                                      fee_type=charge.fee_type,
                                      total_charge_paise=charge.total_amount_paise)
    assert eligibility["eligible"] is False
    assert eligibility["reason"] == "POLICY_DENIED"
    with pytest.raises(PolicyDenied):
        service.waive_fee(charge.fee_charge_id, reason="too big",
                          approved_by="approver.one")


def test_waiver_requires_a_program_policy(account, session):
    """The credit-line program carries no EMI interest waiver policy in the seed
    only if removed; here we delete it and assert the CMS refuses to guess."""
    from sqlalchemy import select

    from cms.models import Policy
    from cms.services.accounts import AccountService
    from cms.services.customers import CustomerService

    relationship = account["relationship"]
    customer = CustomerService(session).open_customer(
        relationship_id=relationship.relationship_id, program_id=PROGRAM_CL,
        first_name="Test", last_name="Line", mobile="9999999999")
    line_account = AccountService(session).create(
        customer_id=customer.customer_id, program_id=PROGRAM_CL,
        allocated_limit_paise=2_000_000)

    policy = session.scalar(select(Policy).where(
        Policy.program_id == PROGRAM_CL,
        Policy.policy_code == "WAIVER_FEE"))
    session.delete(policy)
    session.flush()

    charge = FeeService(session).charge(line_account.account_id,
                                        fee_code="JOINING_FEE")
    with pytest.raises(NotFound):
        WaiverService(session).waive_fee(charge.fee_charge_id, reason="x",
                                         approved_by="approver.one")
    eligibility = WaiverService(session).eligibility(
        line_account.account_id, waiver_type="FEE", amount_paise=1000)
    assert eligibility["eligible"] is False
    assert eligibility["reason"] == "POLICY_MISSING"


def test_emi_interest_waiver_reverses_income_and_tax(account, session):
    acc = account["account"].account_id
    _settle(session, acc, 1_200_000)

    from cms.services.loans import LoanService

    loans = LoanService(session)
    quote = loans.quote_conversion(acc, entry_ids=_purchase_entries(session, acc),
                                   tenure_months=6)
    loans.convert(acc, quote_id=quote.quote_id, consent_ref="C1")

    entry = next(e for e in LedgerService(session).entries(acc, ledger_code="EMI_INTEREST")
                 if e.entry_direction == "C")
    before = LedgerService(session).balance(acc).total_outstanding_paise
    waiver = WaiverService(session).waive_emi_interest(
        entry.entry_id, reason="service gesture", approved_by="approver.one")
    after = LedgerService(session).balance(acc).total_outstanding_paise

    assert waiver.waiver_type == "EMI_INTEREST"
    assert after == before - waiver.waived_amount_paise - waiver.gst_paise


def _purchase_entries(session, account_id):
    return [e.entry_id for e in LedgerService(session).entries(
        account_id, ledger_code="PRINCIPAL")
        if e.entry_direction == "D" and e.component == "PURCHASE"]
