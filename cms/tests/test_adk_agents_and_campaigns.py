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

    # 2. Sensitive SR (CONTACT_UPDATE) blocked when caller is unverified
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
