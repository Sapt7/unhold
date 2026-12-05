"""Tests for Gemini Live API persistence (VoiceSession, VoiceTurn, VoiceAction,
created ServiceRequest issues) and Twilio Media Streams telephony connector."""
from __future__ import annotations

import struct

from agents.telephony import (
    normalize_phone_last10,
    pcm16_24k_to_ulaw_8k,
    resolve_account_by_phone,
    ulaw_8k_to_pcm16_16k,
)


def test_ulaw_pcm_audio_transcoding_roundtrip():
    # Generate 24 kHz sine-like PCM16 signal (300 samples -> 100 8kHz mu-law bytes)
    samples_24k = [int(8000 * ((i % 24) / 12.0 - 1.0)) for i in range(300)]
    pcm_24k = struct.pack(f"<{len(samples_24k)}h", *samples_24k)

    ulaw_8k = pcm16_24k_to_ulaw_8k(pcm_24k)
    assert len(ulaw_8k) == 100

    pcm_16k = ulaw_8k_to_pcm16_16k(ulaw_8k)
    # 100 samples at 8kHz upsampled 2x -> 200 samples (400 bytes) at 16kHz
    assert len(pcm_16k) == 400
    decoded = struct.unpack("<200h", pcm_16k)
    assert max(abs(x) for x in decoded) > 2000


def test_phone_normalization_and_account_lookup(session, account):
    acc = account["account"]
    cust = account["customer"]
    assert normalize_phone_last10("+91-99999 99999") == "9999999999"
    assert normalize_phone_last10("09999999999") == "9999999999"

    hit = resolve_account_by_phone(session, f"+91{cust.customer_mobile_number}")
    assert hit is not None
    assert hit["account_id"] == acc.account_id
    assert hit["customer_id"] == cust.customer_id
    assert resolve_account_by_phone(session, "+911234567890") is None


def test_twilio_inbound_webhook_and_config(client, session, account):
    acc = account["account"]
    cust = account["customer"]
    session.commit()

    # 1. Config endpoint returns webhook URLs without leaking secrets
    cfg = client.get("/api/cms/v1/telephony/config")
    assert cfg.status_code == 200
    body = cfg.json()
    assert body["provider"] == "twilio_media_streams"
    assert "/api/cms/v1/telephony/twilio/inbound" in body["webhooks"]["inbound_voice_url"]
    assert "/api/cms/v1/telephony/twilio/stream" in body["webhooks"]["media_stream_wss"]

    # 2. Known caller -> TwiML <Connect><Stream> carrying resolved account_id
    r_known = client.post(
        "/api/cms/v1/telephony/twilio/inbound",
        data={"From": f"+91{cust.customer_mobile_number}", "CallSid": "CA1234567890"},
    )
    assert r_known.status_code == 200
    assert "application/xml" in r_known.headers["content-type"]
    assert "<Connect><Stream" in r_known.text
    assert acc.account_id in r_known.text
    assert "CA1234567890" in r_known.text

    # 3. Unknown caller -> polite Hangup TwiML
    r_unknown = client.post(
        "/api/cms/v1/telephony/twilio/inbound",
        data={"From": "+911111111111", "CallSid": "CA0000000000"},
    )
    assert r_unknown.status_code == 200
    assert "<Hangup/>" in r_unknown.text


def test_twilio_media_stream_ws_and_session_issues_persistence(client, session, account):
    acc = account["account"]
    session.commit()

    session_id = None
    with client.websocket_connect("/api/cms/v1/telephony/twilio/stream") as ws:
        ws.send_json({"event": "connected", "protocol": "Call", "version": "1.0.0"})
        ws.send_json({
            "event": "start",
            "streamSid": "MZ_TEST_STREAM_01",
            "start": {
                "streamSid": "MZ_TEST_STREAM_01",
                "customParameters": {
                    "account_id": acc.account_id,
                    "mode": "INBOUND",
                    "caller_phone": "+919999999999",
                },
            },
        })
        ws.send_json({"event": "text", "text": "What is my current balance?"})
        resp = ws.receive_json()
        assert resp["event"] == "transcript"
        session_id = resp["session_id"]
        assert session_id
        ws.send_json({"event": "stop"})

    # Verify full conversation persistence: session + transcript + actions + issues
    detail = client.get(f"/api/cms/v1/unhold/sessions/{session_id}")
    assert detail.status_code == 200
    d = detail.json()
    assert d["session"]["channel"] == "TELEPHONY"
    assert d["session"]["status"] == "COMPLETED"
    assert len(d["transcript"]) >= 2
    assert len(d["actions"]) >= 1
    assert d["issue_counts"]["total"] >= 1
    assert d["issue_counts"]["queries"] >= 1
    assert len(d["issues"]) >= 1

    # Dedicated issues endpoint
    issues_resp = client.get(f"/api/cms/v1/unhold/sessions/{session_id}/issues")
    assert issues_resp.status_code == 200
    ij = issues_resp.json()
    assert ij["count"] >= 1
    assert len(ij["queries"]) >= 1
