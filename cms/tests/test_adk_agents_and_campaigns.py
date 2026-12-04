"""End-to-end tests for Google ADK Multi-Agent hierarchy, dynamic program-policy
instructions, VoiceSession/VoiceAction logging, Gemini Live WS bridge, and
Outbound Pre-Due & Delinquency/OTS Campaigns."""
from __future__ import annotations

from datetime import date, timedelta

from agents.inbound import build_inbound_root_agent
from agents.instructions import build_program_policy_brief
from agents.outbound import build_collections_ots_agent, build_pre_due_reminder_agent
from cms.core.ids import new
from cms.models import Bill, Delinquency


def test_adk_agent_hierarchy_and_dynamic_program_policy_brief(session, account):
    root = build_inbound_root_agent()
    assert root.name == "inbound_coordinator"
    sub_names = {a.name for a in root.sub_agents}
    assert sub_names == {
        "query_specialist",
        "request_specialist",
        "dispute_complaint_specialist",
    }

    pre_due = build_pre_due_reminder_agent()
    assert pre_due.name == "pre_due_reminder_agent"
    col_ots = build_collections_ots_agent()
    assert col_ots.name == "collections_ots_agent"

    session.commit()
    brief = build_program_policy_brief(account["account"].account_id)
    assert "Sapphiro Credit Card" in brief
    assert "SR_WAIVER_LATE_PAYMENT_CHARGE" in brief or "Late Payment Charge Waiver" in brief
    assert "CAMPAIGN_PRE_DUE_REMINDER" in brief
    assert "CAMPAIGN_COLLECTIONS_OTS" in brief


def test_inbound_adk_chat_logs_queries_requests_and_escalation(client, session, account):
    acc_id = account["account"].account_id
    session.commit()

    # 1. Customer asks a query
    r1 = client.post("/api/cms/v1/unhold/chat", json={
        "account_id": acc_id,
        "mode": "INBOUND",
        "message": "What is my current available limit?",
    })
    assert r1.status_code == 200
    body1 = r1.json()
    sid = body1["session_id"]
    assert any(a["action_type"] == "QUERY" for a in body1["logged_actions"])

    # 2. Same session: customer asks for Late Payment Charge waiver (no spend yet -> policy denies!)
    r2 = client.post("/api/cms/v1/unhold/chat", json={
        "account_id": acc_id,
        "session_id": sid,
        "mode": "INBOUND",
        "message": "Please waive my late payment charge of INR 400",
    })
    assert r2.status_code == 200
    assert "not permissible" in r2.json()["reply"].lower()

    # 3. Same session: customer requests escalation
    r3 = client.post("/api/cms/v1/unhold/chat", json={
        "account_id": acc_id,
        "session_id": sid,
        "mode": "INBOUND",
        "message": "Please escalate me to a human supervisor",
    })
    assert r3.status_code == 200
    assert any(a["action_type"] == "ESCALATION" for a in r3.json()["logged_actions"])

    # Verify VoiceSession footprint endpoint reflects our session & actions
    r_det = client.get(f"/api/cms/v1/unhold/sessions/{sid}")
    assert r_det.status_code == 200
    assert r_det.json()["session"]["escalated"] is True
    assert len(r_det.json()["actions"]) >= 2


def test_outbound_pre_due_and_collections_ots_campaigns(client, session, account):
    acc = account["account"]
    acc_id = acc.account_id
    today = date.today()

    # Create an unpaid bill due in 2 days (matches Sapphiro CC days_before_due=[5, 2, 0])
    session.add(Bill(
        bill_id=new("bill"),
        account_id=acc_id,
        program_id=acc.program_id,
        bill_number=1,
        bill_type="STANDARD_MAD_TAD",
        billing_period_start=today - timedelta(days=30),
        billing_period_end=today - timedelta(days=1),
        statement_date=today - timedelta(days=1),
        payment_due_date=today + timedelta(days=2),
        total_amount_due_paise=450_000,
        minimum_amount_due_paise=25_000,
        amount_paid_paise=0,
        bill_status="UNPAID",
    ))

    # Also mark account delinquent in BUCKET_60_89 (70 DPD -> OTS eligible!)
    session.add(Delinquency(
        delinquency_id=new("delinquency"),
        account_id=acc_id,
        dpd=70,
        bucket="BUCKET_60_89",
        overdue_amount_paise=2_500_000,
        delinquency_status="DELINQUENT",
        as_of=today,
    ))
    session.commit()

    # Run outbound campaigns
    r_run = client.post("/api/cms/v1/unhold/campaigns/run", json={
        "include_within_window": True,
    })
    assert r_run.status_code == 200
    run_body = r_run.json()
    assert run_body["pre_due_created"] >= 1
    assert run_body["collections_created"] >= 1

    tasks = run_body["tasks"]
    pre_task = next(t for t in tasks if t["campaign_type"] == "PRE_DUE_REMINDER")
    col_task = next(t for t in tasks if t["campaign_type"] == "COLLECTIONS_OTS")
    assert col_task["ots_eligible"] is True

    # Trigger Pre-Due outbound call -> captures PTP
    r_pre = client.post(f"/api/cms/v1/unhold/campaigns/tasks/{pre_task['task_id']}/call", json={})
    assert r_pre.status_code == 200
    assert r_pre.json()["task"]["status"] == "PTP_CAPTURED"
    assert r_pre.json()["task"]["ptp_date"] is not None

    # Trigger Collections/OTS outbound call -> logs ONE_TIME_SETTLEMENT SR routed to COLLECTIONS
    r_col = client.post(f"/api/cms/v1/unhold/campaigns/tasks/{col_task['task_id']}/call", json={})
    assert r_col.status_code == 200
    assert r_col.json()["task"]["status"] == "OTS_LOGGED"
    assert r_col.json()["task"]["service_request_id"] is not None


def test_live_voice_websocket_bridge(client, session, account):
    acc_id = account["account"].account_id
    session.commit()

    with client.websocket_connect(f"/api/cms/v1/unhold/live/{acc_id}?mode=INBOUND") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "session"
        assert hello["session_id"]

        ws.send_json({"type": "text", "text": "What is my outstanding balance?"})
        reply = ws.receive_json()
        assert reply["type"] == "text"
        assert "outstanding" in reply["text"].lower()
        tool_evt = ws.receive_json()
        assert tool_evt["type"] == "tool"
        assert tool_evt["name"] == "answer_customer_query"

        ws.send_json({"type": "close"})


def test_security_and_reliability_hardening(client, session, account):
    from agents.tools import (
        CURRENT_CALLER_VERIFIED,
        answer_customer_query,
        log_service_request,
    )

    acc_id = account["account"].account_id
    session.commit()

    # 1. Malformed JSON in ADK tool returns structured INVALID_JSON instead of crashing
    bad = answer_customer_query(acc_id, "OUTSTANDING_BALANCE", parameters_json="{not-json")
    assert bad["ok"] is False
    assert bad["error"] == "INVALID_JSON"

    # 2. Caller verification (OTP) is off by default; switched on, an unverified
    #    caller cannot change sensitive details.
    import os
    tok0 = CURRENT_CALLER_VERIFIED.set(False)
    try:
        allowed = log_service_request(
            acc_id, "CONTACT_UPDATE", "Update mobile, no OTP configured",
            parameters_json='{"mobile": "9998887775"}',
        )
        assert allowed["ok"] is True
    finally:
        CURRENT_CALLER_VERIFIED.reset(tok0)

    os.environ["CMS_REQUIRE_CALLER_VERIFICATION"] = "1"
    tok = CURRENT_CALLER_VERIFIED.set(False)
    try:
        denied = log_service_request(
            acc_id, "CONTACT_UPDATE", "Update mobile",
            parameters_json='{"mobile": "9998887776"}',
        )
        assert denied["ok"] is False
        assert denied["error"] == "CALLER_VERIFICATION_REQUIRED"
    finally:
        CURRENT_CALLER_VERIFIED.reset(tok)

    # 3. Sensitive SR allowed once caller is verified (OTP/KBA)
    tok2 = CURRENT_CALLER_VERIFIED.set(True)
    try:
        ok = log_service_request(
            acc_id, "CONTACT_UPDATE", "Update mobile after OTP",
            parameters_json='{"mobile": "9998887776"}',
        )
        assert ok["ok"] is True
        assert ok["status"] == "RESOLVED"
    finally:
        CURRENT_CALLER_VERIFIED.reset(tok2)
        os.environ.pop("CMS_REQUIRE_CALLER_VERIFICATION", None)

    # 4. Idempotency-Key replay on POST /unhold/campaigns/run
    r1 = client.post(
        "/api/cms/v1/unhold/campaigns/run",
        json={"include_within_window": True},
        headers={"Idempotency-Key": "camp-idem-001"},
    )
    r2 = client.post(
        "/api/cms/v1/unhold/campaigns/run",
        json={"include_within_window": True},
        headers={"Idempotency-Key": "camp-idem-001"},
    )
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["operation_id"]
    assert r1.json()["replayed"] is False
    assert r2.json()["replayed"] is True


def test_support_vs_deterministic_policies_and_filters(client, session, account):
    acc = account["account"]
    session.commit()

    # 1. Filter by NON_DETERMINISTIC (SUPPORT) setup type: SUPPORT, WAIVER, FORECLOSURE, CANCELLATION
    r_sup = client.get(f"/api/cms/v1/policies?program_id={acc.program_id}&policy_setup_type=NON_DETERMINISTIC")
    assert r_sup.status_code == 200
    sup_items = r_sup.json()["items"]
    assert len(sup_items) >= 4
    assert all(p["policy_category"] in ("SUPPORT", "WAIVER", "FORECLOSURE", "CANCELLATION") for p in sup_items)
    codes = {p["policy_code"] for p in sup_items}
    assert "SUPPORT_BASE_QUERY" in codes
    assert "SUPPORT_BASE_COMPLAINT" in codes

    # 2. Filter by DETERMINISTIC setup type: includes LOAN, FEE, BILL, BILLING_CYCLE, REPAYMENT, DELINQUENCY
    #    and excludes SERVICE_REQUEST, CAMPAIGN, REWARDS, LIMIT, WAIVER, FORECLOSURE, CANCELLATION
    r_det = client.get(f"/api/cms/v1/policies?program_id={acc.program_id}&policy_setup_type=DETERMINISTIC")
    assert r_det.status_code == 200
    det_items = r_det.json()["items"]
    assert len(det_items) >= 5
    det_cats = {p["policy_category"] for p in det_items}
    assert det_cats <= {"FEE", "LOAN", "BILL", "BILLING_CYCLE", "REPAYMENT", "DELINQUENCY"}
    assert "LOAN" in det_cats

    # 2b. ui_only=true excludes SERVICE_REQUEST, CAMPAIGN, REWARDS, LIMIT completely
    r_ui = client.get(f"/api/cms/v1/policies?program_id={acc.program_id}&ui_only=true")
    assert r_ui.status_code == 200
    ui_cats = {p["policy_category"] for p in r_ui.json()["items"]}
    assert ui_cats.isdisjoint({"SERVICE_REQUEST", "CAMPAIGN", "REWARDS", "LIMIT"})

    # 3. Parent-policy-dependent Support Policy (e.g. FEE_WAIVER, LOAN_CONVERSION) without parent policy -> 422
    r_bad = client.post(
        f"/api/cms/v1/programs/{acc.program_id}/policies",
        json={
            "policy_code": "SUPPORT_NO_TAG",
            "policy_category": "SUPPORT",
            "policy_name": "Invalid Untagged Loan Conversion Policy",
            "rules": {
                "policy_setup_type": "NON_DETERMINISTIC",
                "applies_to_category": "SUPPORT",
                "catalogue_code": "LOAN_CONVERSION",
                "agent_instructions": "Missing parent deterministic loan policy.",
            },
        },
        headers={"X-Actor": "product.maker"},
    )
    assert r_bad.status_code == 422

    # 3b. Standalone Non-Deterministic policy (e.g. CARD_REPLACEMENT) succeeds without parent deterministic policy
    r_standalone = client.post(
        f"/api/cms/v1/programs/{acc.program_id}/policies",
        json={
            "policy_code": "SUPPORT_CARD_REPLACEMENT_STANDALONE",
            "policy_category": "SUPPORT",
            "policy_name": "Support Policy: Card Replacement",
            "rules": {
                "policy_setup_type": "NON_DETERMINISTIC",
                "applies_to_category": "SUPPORT",
                "catalogue_code": "CARD_REPLACEMENT",
                "agent_instructions": "Confirm delivery address and log CARD_REPLACEMENT.",
            },
        },
        headers={"X-Actor": "product.maker"},
    )
    assert r_standalone.status_code == 201

    # 4. Create Support Policy tagged to existing deterministic policy -> DRAFT (NOT accessible to agents yet!)
    r_create = client.post(
        f"/api/cms/v1/programs/{acc.program_id}/policies",
        json={
            "policy_code": "SUPPORT_BUREAU_DISPUTE",
            "policy_category": "SUPPORT",
            "policy_name": "Support Policy: Bureau Dispute Handling",
            "rules": {
                "policy_setup_type": "SUPPORT",
                "applies_to_category": "COMPLAINT",
                "catalogue_code": "BUREAU_DISPUTE",
                "tagged_deterministic_policy_code": "DELINQUENCY_BLOCK_CODE_V1",
                "agent_instructions": "Ask for the exact reporting month and bureau name before logging BUREAU_DISPUTE.",
            },
        },
        headers={"X-Actor": "product.maker"},
    )
    assert r_create.status_code == 201
    pol_id = r_create.json()["policy_id"]
    assert r_create.json()["status"] == "DRAFT"

    # Before Checker activation: NOT in agent instructions!
    brief_before = build_program_policy_brief(acc.account_id)
    assert "Bureau Dispute Handling" not in brief_before

    # After Checker activation: accessible to agents!
    r_act = client.post(
        f"/api/cms/v1/policies/{pol_id}/activate",
        headers={"X-Actor": "product.checker"},
    )
    assert r_act.status_code == 200

    brief = build_program_policy_brief(acc.account_id)
    assert "ACTIVE SUPPORT POLICIES (AGENT INSTRUCTIONS)" in brief
    assert "Bureau Dispute Handling" in brief
    assert "Ask for the exact reporting month and bureau name" in brief


def test_program_and_policy_maker_checker_team_permissions(client, session, monkeypatch):
    from cms.core import config
    from cms.services.rbac import RbacService

    rbac = RbacService(session)
    rbac.ensure_defaults()
    session.commit()

    # Verify team-inherited Maker & Checker permissions
    maker = rbac.user_by_code("product.maker")
    checker = rbac.user_by_code("product.checker")
    maker_perms = rbac.serialize_user(maker)["permissions"]
    checker_perms = rbac.serialize_user(checker)["permissions"]

    assert maker_perms["programs"]["features"]["create_program"] is True
    assert maker_perms["programs"]["features"]["activate_program"] is False
    assert maker_perms["policies"]["features"]["create_policy"] is True
    assert maker_perms["policies"]["features"]["activate_policy"] is False

    assert checker_perms["programs"]["features"]["create_program"] is False
    assert checker_perms["programs"]["features"]["activate_program"] is True
    assert checker_perms["policies"]["features"]["create_policy"] is False
    assert checker_perms["policies"]["features"]["activate_policy"] is True

    # Enable server-side RBAC enforcement
    monkeypatch.setattr(config, "settings", config.Settings(enforce_rbac=True))
    import cms.core.security as sec
    monkeypatch.setattr(sec, "settings", config.settings)

    cid = client.get("/api/cms/v1/clients", headers={"X-Actor": "admin"}).json()["items"][0]["client_id"]
    pid = client.get("/api/cms/v1/products", headers={"X-Actor": "admin"}).json()["items"][0]["product_id"]

    # Checker cannot draft a new program
    r_forbid = client.post("/api/cms/v1/programs", json={
        "client_id": cid, "product_id": pid, "programme_code": "MC_TEST_1",
        "program_name": "Maker Checker Card", "default_bill_type": "STANDARD_MAD_TAD",
    }, headers={"X-Actor": "product.checker"})
    assert r_forbid.status_code == 403

    # Maker drafts a new program -> DRAFT
    r_draft = client.post("/api/cms/v1/programs", json={
        "client_id": cid, "product_id": pid, "programme_code": "MC_TEST_1",
        "program_name": "Maker Checker Card", "default_bill_type": "STANDARD_MAD_TAD",
    }, headers={"X-Actor": "product.maker"})
    assert r_draft.status_code == 201
    prog = r_draft.json()
    assert prog["status"] == "DRAFT"
    assert prog["created_by"] == "product.maker"

    # Maker cannot activate it (lacks Checker permission)
    r_m_act = client.post(
        f"/api/cms/v1/programs/{prog['program_id']}/activate",
        headers={"X-Actor": "product.maker"},
    )
    assert r_m_act.status_code == 403

    # Checker approves & activates -> ACTIVE
    r_c_act = client.post(
        f"/api/cms/v1/programs/{prog['program_id']}/activate",
        headers={"X-Actor": "product.checker"},
    )
    assert r_c_act.status_code == 200
    assert r_c_act.json()["status"] == "ACTIVE"
    assert r_c_act.json()["approved_by"] == "product.checker"
