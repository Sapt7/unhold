"""The ten limit parameters and the four transitions."""
import pytest

from cms.core.errors import Conflict
from cms.services.authorisations import AuthorisationService, SettlementService
from cms.services.disputes import DisputeService
from cms.services.fees import FeeService
from cms.services.ledger import LedgerService
from cms.services.loans import LoanService


def _auth(session, acc, amount, channel="ECOM"):
    return AuthorisationService(session).authorise(
        account_id=acc, amount_paise=amount, channel=channel, merchant_name="Store")


def _purchase(session, acc, amount):
    auth = _auth(session, acc, amount)
    return SettlementService(session).settle(auth.authorisation_id)


def test_every_parameter_is_exposed(account, session):
    limits = LedgerService(session).limits.snapshot(account["account"].account_id)
    for key in ("total_paise", "used_paise", "cash_used_paise", "cash_total_paise",
                "open_to_buy_paise", "cash_open_to_buy_paise",
                "authorisation_hold_paise", "dispute_hold_paise",
                "surplus_hold_paise", "emi_hold_paise", "surplus_paise"):
        assert key in limits


def test_cash_sub_limit_cannot_exceed_total(account, session):
    from cms.services.limits import LimitsService

    with pytest.raises(Conflict) as exc:
        LimitsService(session).adjust(account["account"].account_id,
                                      new_cash=20_000_000, reason="test", actor="ops")
    assert exc.value.code == "CASH_LIMIT_ABOVE_OVERALL"


def test_authorisation_only_moves_hold_and_otb(account, session):
    acc = account["account"].account_id
    _auth(session, acc, 1_000_000)
    limits = LedgerService(session).limits.get(acc)

    assert limits.account_hold_authorisation == 1_000_000
    assert limits.account_used_limit == 0
    assert limits.open_to_buy == 9_000_000


def test_settlement_moves_hold_to_used(account, session):
    acc = account["account"].account_id
    _purchase(session, acc, 1_000_000)
    limits = LedgerService(session).limits.get(acc)

    assert limits.account_hold_authorisation == 0
    assert limits.account_used_limit == 1_000_000
    assert limits.open_to_buy == 9_000_000


def test_reversal_returns_open_to_buy(account, session):
    acc = account["account"].account_id
    auth = _auth(session, acc, 1_000_000)
    hold = session.get(__import__("cms.models", fromlist=["LimitHold"]).LimitHold,
                       auth.hold_id)
    LedgerService(session).limits.release(hold.hold_id, status="REVERSED")

    limits = LedgerService(session).limits.get(acc)
    assert limits.account_hold_authorisation == 0
    assert limits.open_to_buy == 10_000_000


def test_emi_conversion_moves_used_into_emi_hold(account, session):
    acc = account["account"].account_id
    _purchase(session, acc, 1_200_000)
    entry = next(e for e in LedgerService(session).entries(acc, ledger_code="PRINCIPAL")
                 if e.component == "PURCHASE")
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=9)
    loan = service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")
    first = service.schedule(loan.loan_id)[0]

    limits = LedgerService(session).limits.get(acc)
    # the ring-fence keeps everything except the first instalment
    assert limits.account_hold_emi == 1_200_000 - first.principal_paise
    # the instalment came back as used, with its finance charge, GST and the
    # processing fee the loan policy charges
    fees = sum(f.total_amount_paise for f in FeeService(session).list(acc))
    expected_used = (first.principal_paise + first.interest_paise
                     + first.gst_paise + fees)
    assert limits.account_used_limit == expected_used
    assert limits.open_to_buy == 10_000_000 - expected_used - limits.account_hold_emi


def test_emi_posting_releases_the_hold_into_used(account, session):
    acc = account["account"].account_id
    _purchase(session, acc, 1_200_000)
    entry = next(e for e in LedgerService(session).entries(acc, ledger_code="PRINCIPAL")
                 if e.component == "PURCHASE")
    service = LoanService(session)
    quote = service.quote_conversion(acc, entry_ids=[entry.entry_id], tenure_months=6)
    loan = service.convert(acc, quote_id=quote.quote_id, consent_ref="C1")

    before = LedgerService(session).limits.get(acc)
    emi_before, used_before = before.account_hold_emi, before.account_used_limit
    installment = service.post_installment(loan.loan_id, 2)
    after = LedgerService(session).limits.get(acc)

    assert after.account_hold_emi == emi_before - installment.principal_paise
    assert after.account_used_limit > used_before


def test_policy_decides_whether_a_fee_touches_the_limit(account, session):

    from cms.models import Policy
    from cms.seed import PROGRAM_CC

    acc = account["account"].account_id
    policy = session.query(Policy).filter_by(
        program_id=PROGRAM_CC, policy_code="LIMIT_INCLUSION").one()

    FeeService(session).charge(acc, fee_code="JOINING_FEE")
    included = LedgerService(session).limits.get(acc).account_used_limit
    assert included == 59_000

    policy.rules = {"fees": False, "charges": False, "emi_interest": False,
                    "gst": False}
    session.flush()
    FeeService(session).charge(acc, fee_code="JOINING_FEE")
    assert LedgerService(session).limits.get(acc).account_used_limit == included


def test_dispute_hold_when_unpaid(account, session):
    acc = account["account"].account_id
    _purchase(session, acc, 500_000)
    DisputeService(session).open(acc, amount_paise=500_000, paid=False, reason="fraud")

    limits = LedgerService(session).limits.get(acc)
    # the chargeback credits the receivable and holds the same amount, so the
    # customer's availability is unchanged while the case is open
    assert limits.account_hold_dispute == 500_000
    assert limits.account_hold_surplus == 0
    assert limits.account_used_limit == 0
    assert limits.open_to_buy == 9_500_000


def test_dispute_hold_when_paid_uses_surplus_hold(account, session):
    acc = account["account"].account_id
    _purchase(session, acc, 500_000)
    DisputeService(session).open(acc, amount_paise=500_000, paid=True, reason="fraud")

    limits = LedgerService(session).limits.get(acc)
    assert limits.account_hold_surplus == 500_000
    assert limits.account_hold_dispute == 0


def test_merchant_liable_unpaid_returns_open_to_buy(account, session):
    acc = account["account"].account_id
    _purchase(session, acc, 500_000)
    dispute = DisputeService(session).open(acc, amount_paise=500_000, paid=False)
    before = LedgerService(session).limits.get(acc).open_to_buy

    result = DisputeService(session).resolve(dispute.dispute_id, merchant_liable=True)
    after = LedgerService(session).limits.get(acc)

    assert result["branch"] == "MERCHANT_LIABLE_UNPAID"
    assert after.account_hold_dispute == 0
    assert after.open_to_buy == before + 500_000


def test_merchant_liable_paid_becomes_surplus(account, session):
    acc = account["account"].account_id
    _purchase(session, acc, 500_000)
    dispute = DisputeService(session).open(acc, amount_paise=500_000, paid=True)
    DisputeService(session).resolve(dispute.dispute_id, merchant_liable=True)

    limits = LedgerService(session).limits.get(acc)
    assert limits.account_hold_surplus == 0
    assert limits.account_surplus == 500_000


def test_customer_liable_goes_back_to_used(account, session):
    acc = account["account"].account_id
    _purchase(session, acc, 500_000)
    dispute = DisputeService(session).open(acc, amount_paise=500_000, paid=False)
    used_before = LedgerService(session).limits.get(acc).account_used_limit
    DisputeService(session).resolve(dispute.dispute_id, merchant_liable=False)

    limits = LedgerService(session).limits.get(acc)
    assert limits.account_hold_dispute == 0
    assert limits.account_used_limit == used_before + 500_000


def test_provisional_credit_releases_the_hold(account, session):
    acc = account["account"].account_id
    _purchase(session, acc, 500_000)
    dispute = DisputeService(session).open(acc, amount_paise=500_000, paid=False)
    DisputeService(session).provisional_credit(dispute.dispute_id)

    limits = LedgerService(session).limits.get(acc)
    assert limits.account_hold_dispute == 0


def test_surplus_hold_resolution_releases_to_open_to_buy(account, session):
    acc = account["account"].account_id
    _purchase(session, acc, 500_000)
    dispute = DisputeService(session).open(acc, amount_paise=500_000, paid=True)
    session.refresh(dispute)
    before = LedgerService(session).limits.get(acc).open_to_buy

    result = DisputeService(session).resolve(dispute.dispute_id, merchant_liable=False)
    after = LedgerService(session).limits.get(acc)

    assert result["branch"] == "SURPLUS_HOLD_RELEASED"
    assert after.account_hold_surplus == 0
    assert after.open_to_buy == before + 500_000
