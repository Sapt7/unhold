"""Tests for the per-program Permissible Service Request Policy framework
and Voice Agent pre-flight lookup + policy-gated SR creation."""
from __future__ import annotations

from datetime import date, timedelta

from cms.core.ids import new
from cms.models import (Account, BucketBalanceAudit, Delinquency)
from cms.seed import PROGRAM_CC, PROGRAM_CL
from cms.services.blockcodes import BlockCodeService
from cms.services.policy import validate_rules
from cms.services.sr_policy import ServiceRequestPolicyService
from cms.core.errors import ValidationFailed

import pytest


def _seed_spend(session, account: Account, *, count: int, amount_paise: int) -> None:
    """Post `count` settled spend debits on today's date via the real LedgerService."""
    from cms.services.ledger import LedgerService, Line

    ledger = LedgerService(session)
    for i in range(count):
        ledger.post_voucher(
            account=account,
            event_type="PURCHASE_SETTLEMENT",
            lines=[
                Line("PRINCIPAL", "D", amount_paise, component="PURCHASE"),
                Line("MERCHANT_PAYABLE", "C", amount_paise, component="PURCHASE"),
            ],
            narrative=f"Test spend #{i + 1}",
        )
    session.flush()


def test_validator_requires_attached_fee_policy_for_fee_waiver():
    with pytest.raises(ValidationFailed):
        validate_rules("SERVICE_REQUEST", {
            "service_request_code": "FEE_WAIVER",
            "is_numeric": True,
            "slabs": [{"min_amount_paise": 100, "max_amount_paise": 50000, "action": "AUTO_RESOLVE"}],
        })


def _make_cl_account(session, relationship_id: str) -> Account:
    from cms.services.accounts import AccountService
    from cms.services.customers import CustomerService

    customer = CustomerService(session).open_customer(
        relationship_id=relationship_id, program_id=PROGRAM_CL,
        first_name="Test", last_name="Line", mobile="9999999999",
    )
    acc = AccountService(session).create(
        customer_id=customer.customer_id, program_id=PROGRAM_CL,
        allocated_limit_paise=5_000_000, cash_limit_paise=1_000_000,
        open_date=date.today() - timedelta(days=120),
    )
    session.flush()
    return acc


def test_per_program_policies_and_fee_attachment(session, account):
    acc_cc = account["account"]
    acc_cl = _make_cl_account(session, account["relationship"].relationship_id)
    svc = ServiceRequestPolicyService(session)

    cc_policies = svc.list_for_program(PROGRAM_CC)
    codes = {p.policy_code for p in cc_policies}
    assert "SR_WAIVER_LATE_PAYMENT_CHARGE" in codes
    assert "SR_WAIVER_ANNUAL_MEMBERSHIP_FEE" in codes
    assert "SR_PERMISSIBLE_INTEREST_WAIVER" in codes
    assert "SR_PERMISSIBLE_LIMIT_INCREASE" in codes
    assert "SR_PERMISSIBLE_SUPPLEMENTARY_CARD" in codes
    assert "SR_PERMISSIBLE_ADDON_CARD" in codes
    assert "SR_PERMISSIBLE_ONE_TIME_SETTLEMENT" in codes

    # Give both accounts healthy spend activity
    _seed_spend(session, acc_cc, count=3, amount_paise=200000)
    _seed_spend(session, acc_cl, count=3, amount_paise=200000)

    # Same ₹400 LPC waiver: AUTO_RESOLVE on Sapphiro CC (cap ₹500), REQUIRE_APPROVAL on PayTM CL (cap ₹250)
    res_cc = svc.evaluate(
        acc_cc.account_id, "FEE_WAIVER",
        fee_policy_code="LATE_PAYMENT_CHARGE", requested_amount_paise=40000,
    )
    res_cl = svc.evaluate(
        acc_cl.account_id, "FEE_WAIVER",
        fee_policy_code="LATE_PAYMENT_CHARGE", requested_amount_paise=40000,
    )
    assert res_cc["permitted"] is True
    assert res_cc["decision"] == "AUTO_RESOLVE"
    assert res_cc["workflow_type"] == "STP"
    assert res_cc["attached_fee_policy_code"] == "LATE_PAYMENT_CHARGE"

    assert res_cl["permitted"] is True
    assert res_cl["decision"] == "REQUIRE_APPROVAL"
    assert res_cl["workflow_type"] == "NSTP"
    assert res_cl["approval_team"] == "CARD_OPS"


def test_five_gating_criteria_enforcement(session, account):
    acc = account["account"]
    svc = ServiceRequestPolicyService(session)

    # Gate 2 & 3: No transactions yet -> fails min_cycle_txn_count & min_cycle_txn_value_paise
    res = svc.evaluate(
        acc.account_id, "FEE_WAIVER",
        fee_policy_code="ANNUAL_MEMBERSHIP_FEE", requested_amount_paise=50000,
    )
    assert res["permitted"] is False
    failed_criteria = {c["criterion"] for c in res["gating_checks"] if not c["passed"]}
    assert "min_cycle_txn_count" in failed_criteria
    assert "min_cycle_txn_value_paise" in failed_criteria

    # Satisfy cycle spend (3 txns of ₹2,000 = ₹6,000 >= ₹5,000)
    _seed_spend(session, acc, count=3, amount_paise=200000)
    res_ok = svc.evaluate(
        acc.account_id, "FEE_WAIVER",
        fee_policy_code="ANNUAL_MEMBERSHIP_FEE", requested_amount_paise=50000,
    )
    assert res_ok["permitted"] is True
    assert res_ok["decision"] == "AUTO_RESOLVE"

    # Gate 5: Non-restrictive ACCOUNT_VIP should STILL PASS
    BlockCodeService(session).apply(
        account_id=acc.account_id, alias="ACCOUNT_VIP", reason="VIP customer", actor="test"
    )
    res_vip = svc.evaluate(
        acc.account_id, "FEE_WAIVER",
        fee_policy_code="ANNUAL_MEMBERSHIP_FEE", requested_amount_paise=50000,
    )
    assert res_vip["permitted"] is True

    # Gate 5: Restrictive ACCOUNT_TEMP_BLOCK should FAIL
    BlockCodeService(session).apply(
        account_id=acc.account_id, alias="ACCOUNT_TEMP_BLOCK", reason="Temp block", actor="test"
    )
    res_blk = svc.evaluate(
        acc.account_id, "FEE_WAIVER",
        fee_policy_code="ANNUAL_MEMBERSHIP_FEE", requested_amount_paise=50000,
    )
    assert res_blk["permitted"] is False
    assert "disallow_restrictive_block_code" in {
        c["criterion"] for c in res_blk["gating_checks"] if not c["passed"]
    }

    # Gate 4: Historic DPD > 0 fails Annual Membership Fee (max_historic_dpd = 0)
    session.add(BucketBalanceAudit(
        bucket_balance_audit_id=new("bucket_balance"),
        account_id=acc.account_id,
        old_bucket="CURRENT", new_bucket="BUCKET_1_29",
        dpd=15, amount_paise=100000, event="EOD_AGEING",
    ))
    session.flush()
    res_hist = svc.evaluate(
        acc.account_id, "FEE_WAIVER",
        fee_policy_code="ANNUAL_MEMBERSHIP_FEE", requested_amount_paise=50000,
    )
    assert res_hist["permitted"] is False
    assert "max_historic_dpd" in {
        c["criterion"] for c in res_hist["gating_checks"] if not c["passed"]
    }

    # Gate 1: Current delinquency fails disallow_current_delinquency
    session.add(Delinquency(
        delinquency_id=new("delinquency"),
        account_id=acc.account_id,
        dpd=12, bucket="BUCKET_1_29", delinquency_status="DELINQUENT",
        as_of=date.today(),
    ))
    session.flush()
    res_del = svc.evaluate(
        acc.account_id, "FEE_WAIVER",
        fee_policy_code="LATE_PAYMENT_CHARGE", requested_amount_paise=30000,
    )
    assert res_del["permitted"] is False
    assert "disallow_current_delinquency" in {
        c["criterion"] for c in res_del["gating_checks"] if not c["passed"]
    }


def test_numeric_slabs_routing_and_voice_agent_api(client, session, account):
    acc = account["account"]
    _seed_spend(session, acc, count=4, amount_paise=200000)
    session.commit()

    # 1. Pre-flight check via Voice Agent API: EMI Interest Waiver ₹1,500 -> LOAN_OPS approval
    r = client.post("/api/cms/v1/unhold/policy-check", json={
        "account_id": acc.account_id,
        "service_request_code": "INTEREST_WAIVER",
        "requested_amount_paise": 150000,
    })
    assert r.status_code == 200
    body = r.json()
    assert body["permitted"] is True
    assert body["decision"] == "REQUIRE_APPROVAL"
    assert body["approval_team"] == "LOAN_OPS"

    # 2. Higher slab: EMI Interest Waiver ₹3,000 -> COLLECTIONS approval
    r2 = client.post("/api/cms/v1/unhold/policy-check", json={
        "account_id": acc.account_id,
        "service_request_code": "INTEREST_WAIVER",
        "requested_amount_paise": 300000,
    })
    assert r2.status_code == 200
    assert r2.json()["approval_team"] == "COLLECTIONS"

    # 3. Credit Limit Increase above program cap -> DENIED
    r3 = client.post("/api/cms/v1/unhold/policy-check", json={
        "account_id": acc.account_id,
        "service_request_code": "LIMIT_INCREASE",
        "requested_amount_paise": 90000000,
    })
    assert r3.status_code == 200
    assert r3.json()["permitted"] is False
    assert r3.json()["reason_code"] == "SLAB_DENIED"

    # 4. Voice Agent attempts to log denied Limit Increase -> blocked with 403, no SR created
    r_deny = client.post("/api/cms/v1/unhold/service-requests", json={
        "account_id": acc.account_id,
        "service_request_code": "LIMIT_INCREASE",
        "requested_amount_paise": 90000000,
        "description": "Customer asked for 9L limit",
    })
    assert r_deny.status_code == 403

    # 5. Voice Agent logs Supplementary Card on Sapphiro CC -> AUTO_RESOLVE (STP, executed!)
    r_supp = client.post("/api/cms/v1/unhold/service-requests", json={
        "account_id": acc.account_id,
        "service_request_code": "SUPPLEMENTARY_CARD",
        "description": "Self supplementary card via voice",
        "agent_code": "voice.maya",
    })
    assert r_supp.status_code == 201
    supp_body = r_supp.json()
    assert supp_body["logged"] is True
    assert supp_body["evaluation"]["decision"] == "AUTO_RESOLVE"
    assert supp_body["service_request"]["status"] == "RESOLVED"
    assert supp_body["service_request"]["workflow_type"] == "STP"

    # 6. Voice Agent logs OTS waiver of ₹20,000 -> routed to COLLECTIONS team (NSTP)
    r_ots = client.post("/api/cms/v1/unhold/service-requests", json={
        "account_id": acc.account_id,
        "service_request_code": "ONE_TIME_SETTLEMENT",
        "requested_amount_paise": 2000000,
        "description": "Customer requested OTS",
    })
    assert r_ots.status_code == 201
    ots_body = r_ots.json()
    assert ots_body["evaluation"]["decision"] == "REQUIRE_APPROVAL"
    assert ots_body["evaluation"]["approval_team"] == "COLLECTIONS"
    assert ots_body["service_request"]["status"] == "PENDING_APPROVAL"

    # 7. Program permissible-policies listing endpoint
    r_list = client.get(f"/api/cms/v1/programs/{PROGRAM_CC}/permissible-policies")
    assert r_list.status_code == 200
    assert r_list.json()["count"] >= 12
