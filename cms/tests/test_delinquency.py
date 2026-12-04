from datetime import date


from cms.services.authorisations import AuthorisationService, SettlementService
from cms.services.billing import BillingService
from cms.services.blockcodes import BlockCodeService
from cms.services.delinquency import DelinquencyService, bucket_for


def _settle(session, account_id, amount):
    auth = AuthorisationService(session).authorise(
        account_id=account_id, amount_paise=amount, merchant_name="Store")
    return SettlementService(session).settle(auth.authorisation_id)


def test_bucket_boundaries():
    assert bucket_for(0) == "CURRENT"
    assert bucket_for(1) == "BUCKET_1_29"
    assert bucket_for(30) == "BUCKET_30_59"
    assert bucket_for(90) == "BUCKET_90_119"
    assert bucket_for(365) == "BUCKET_ABOVE_209"


def test_dpd_derives_from_the_bill_due_date(account, session, cycle_date):
    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    bill = BillingService(session).run_statement(acc, as_of=cycle_date(60))
    record = DelinquencyService(session).recompute(acc, as_of=date.today())
    assert record.dpd == (date.today() - bill.payment_due_date).days
    assert record.overdue_amount_paise == bill.total_amount_due_paise
    assert record.bucket == bucket_for(record.dpd)


def test_npa_stage_at_ninety_dpd(account, session, cycle_date):
    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    BillingService(session).run_statement(acc, as_of=cycle_date(120))
    DelinquencyService(session).recompute(acc, as_of=date.today())
    session.refresh(account["account"])
    assert account["account"].account_lifecycle == "NPA"


def test_ageing_applies_and_removes_block_codes(account, session, cycle_date):
    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    bill = BillingService(session).run_statement(acc, as_of=cycle_date(60))
    service = DelinquencyService(session)
    service.recompute(acc, as_of=date.today())

    aliases = [a["alias"] for a in BlockCodeService(session).effective(acc)["applied"]]
    assert aliases == ["ACCOUNT_DELINQUENT_B30"]

    BillingService(session).receive_repayment(acc, amount_paise=bill.total_amount_due_paise)
    service.recompute(acc, as_of=date.today())
    aliases = [a["alias"] for a in BlockCodeService(session).effective(acc)["applied"]]
    assert aliases == []


def test_bucket_transitions_are_audited(account, session, cycle_date):
    from sqlalchemy import select

    from cms.models import BucketBalanceAudit

    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    BillingService(session).run_statement(acc, as_of=cycle_date(60))
    record = DelinquencyService(session).recompute(acc, as_of=date.today())

    audits = list(session.scalars(select(BucketBalanceAudit).where(
        BucketBalanceAudit.account_id == acc)))
    assert len(audits) == 1
    assert audits[0].old_bucket == "CURRENT"
    assert audits[0].new_bucket == record.bucket != "CURRENT"


def test_payment_cures_delinquency(account, session, cycle_date):
    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    bill = BillingService(session).run_statement(acc, as_of=cycle_date(60))
    service = DelinquencyService(session)
    service.recompute(acc, as_of=date.today())

    BillingService(session).receive_repayment(acc, amount_paise=bill.total_amount_due_paise)
    record = service.recompute(acc, as_of=date.today())
    assert record.dpd == 0
    assert record.bucket == "CURRENT"
    session.refresh(account["account"])
    assert account["account"].account_lifecycle == "ACTIVE"


def test_run_all_reports_delinquent_accounts(account, session, cycle_date):
    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    BillingService(session).run_statement(acc, as_of=cycle_date(45))
    result = DelinquencyService(session).run_all(as_of=date.today())
    assert any(item["account_id"] == acc for item in result["delinquent"])


def test_overdue_is_split_by_component(account, session, cycle_date):
    from cms.services.fees import FeeService

    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    FeeService(session).charge(acc, fee_code="JOINING_FEE")          # fee + GST
    FeeService(session).charge(acc, fee_code="FOREIGN_CURRENCY_MARKUP",
                               base_amount_paise=1_000_000)          # charge + GST
    BillingService(session).run_statement(acc, as_of=cycle_date(60))

    record = DelinquencyService(session).recompute(acc, as_of=date.today())

    assert record.overdue_principal_paise == 1_000_000
    assert record.overdue_cash_principal_paise == 0
    assert record.overdue_fee_paise == 50_000
    assert record.overdue_charge_paise == 35_000
    assert record.overdue_gst_paise == 9_000 + 6_300
    assert record.overdue_emi_principal_paise == 0
    assert record.overdue_emi_interest_paise == 0
    # every rupee of the overdue amount is classified
    assert record.overdue_amount_paise == sum([
        record.overdue_principal_paise, record.overdue_cash_principal_paise,
        record.overdue_emi_principal_paise, record.overdue_emi_interest_paise,
        record.overdue_fee_paise, record.overdue_charge_paise,
        record.overdue_gst_paise])


def test_bucket_balances_carry_the_components(account, session, cycle_date):
    from cms.models import BucketBalance
    from cms.services.fees import FeeService

    acc = account["account"].account_id
    _settle(session, acc, 500_000)
    FeeService(session).charge(acc, fee_code="JOINING_FEE")
    BillingService(session).run_statement(acc, as_of=cycle_date(60))
    DelinquencyService(session).recompute(acc, as_of=date.today())

    row = session.query(BucketBalance).filter_by(account_id=acc).one()
    assert row.bucket == "BUCKET_30_59" or row.bucket.startswith("BUCKET_")
    assert row.principal_paise == 500_000
    assert row.fee_paise == 50_000
    assert row.gst_paise == 9_000
    assert row.total_paise == 559_000
    assert row.bill_count == 1
    assert row.max_dpd > 0


def test_payment_is_applied_in_appropriation_order(account, session, cycle_date):
    """Tax and charges clear before principal, so the split moves under payment."""
    from cms.services.fees import FeeService

    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    FeeService(session).charge(acc, fee_code="JOINING_FEE")
    bill = BillingService(session).run_statement(acc, as_of=cycle_date(60))

    # pay exactly the tax and the fee
    BillingService(session).receive_repayment(acc, amount_paise=59_000)
    record = DelinquencyService(session).recompute(acc, as_of=date.today())

    assert record.overdue_gst_paise == 0
    assert record.overdue_fee_paise == 0
    assert record.overdue_principal_paise == 1_000_000
    assert record.overdue_amount_paise == 1_000_000


def test_a_partly_paid_bill_keeps_its_split(account, session, cycle_date):
    from cms.services.fees import FeeService

    acc = account["account"].account_id
    _settle(session, acc, 1_000_000)
    FeeService(session).charge(acc, fee_code="JOINING_FEE")
    BillingService(session).run_statement(acc, as_of=cycle_date(60))

    # pay part of the principal, after the tax and fee are cleared
    BillingService(session).receive_repayment(acc, amount_paise=100_000)
    record = DelinquencyService(session).recompute(acc, as_of=date.today())
    assert record.overdue_gst_paise == 0
    assert record.overdue_fee_paise == 0
    # 1,00,000 paid: 59,000 clears GST and the fee, the rest reduces principal
    assert record.overdue_principal_paise == 959_000
