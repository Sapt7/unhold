"""Telephony connector bridging real PSTN / SIP phone calls (Twilio Media Streams)
directly to Google ADK + Gemini Live API.

Audio pipeline (pure Python, zero C / audioop dependencies):
  - Inbound (caller -> Gemini):  8 kHz G.711 mu-law -> 16 kHz Linear PCM16
  - Outbound (Gemini -> caller): 24 kHz Linear PCM16 -> 8 kHz G.711 mu-law

Every telephony call is automatically persisted to:
  - VoiceSession (channel="TELEPHONY", direction="INBOUND"|"OUTBOUND")
  - VoiceTurn    (live customer + agent transcriptions + tool traces)
  - VoiceAction  (every agent tool action & CMS mutation)
  - ServiceRequest (every Query, Service Request, or Complaint created live)
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import struct
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import WebSocket, WebSocketDisconnect
from google.adk.agents import LiveRequestQueue
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.runners import Runner
from google.genai import types
from sqlalchemy import select

from agents.config import ADK_APP_NAME, ADK_LIVE_MODEL, has_gemini_api_key
from agents.instructions import build_outbound_task_brief, build_program_policy_brief
from agents.runtime import (
    _SESSION_SERVICE,
    _append_voice_turn_sync,
    _build_agent,
    _close_voice_session_sync,
    _ensure_voice_session,
    run_agent_turn,
)
from agents.tools import (
    CURRENT_ACCOUNT_ID,
    CURRENT_AGENT_CODE,
    CURRENT_CALLER_VERIFIED,
    CURRENT_VOICE_SESSION_ID,
)
from cms.core.db import session_scope
from cms.models import Account, Customer, VoiceSession

# ---------------------------------------------------------------------------
# Pure-Python ITU-T G.711 mu-law <-> Linear PCM16 + Resampling (8k <-> 16k/24k)
# ---------------------------------------------------------------------------
_ULAW_BIAS = 0x84
_ULAW_CLIP = 32635


def _build_ulaw_decode_table() -> tuple[int, ...]:
    table: list[int] = []
    for byte in range(256):
        u = (~byte) & 0xFF
        sign = u & 0x80
        exponent = (u >> 4) & 0x07
        mantissa = u & 0x0F
        sample = ((mantissa << 3) + _ULAW_BIAS) << exponent
        sample -= _ULAW_BIAS
        table.append(-sample if sign else sample)
    return tuple(table)


_ULAW_DECODE_TABLE: tuple[int, ...] = _build_ulaw_decode_table()


def _linear_to_ulaw_byte(sample: int) -> int:
    sign = 0
    if sample < 0:
        sign = 0x80
        sample = -sample
    if sample > _ULAW_CLIP:
        sample = _ULAW_CLIP
    sample += _ULAW_BIAS
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not (sample & mask):
        exponent -= 1
        mask >>= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF


def ulaw_8k_to_pcm16_16k(ulaw_bytes: bytes) -> bytes:
    """Decode 8 kHz G.711 mu-law bytes and upsample 2x to 16 kHz PCM16 (little-endian)."""
    n = len(ulaw_bytes)
    if n == 0:
        return b""
    samples = [_ULAW_DECODE_TABLE[b] for b in ulaw_bytes]
    out: list[int] = []
    for i in range(n):
        s0 = samples[i]
        s1 = samples[i + 1] if i + 1 < n else s0
        out.append(s0)
        out.append((s0 + s1) >> 1)
    return struct.pack(f"<{len(out)}h", *out)


def pcm16_24k_to_ulaw_8k(pcm24k_bytes: bytes) -> bytes:
    """Downsample 24 kHz PCM16 (little-endian) 3x to 8 kHz and encode as G.711 mu-law."""
    n_samples = len(pcm24k_bytes) // 2
    if n_samples < 3:
        return b""
    usable = (n_samples // 3) * 3
    samples = struct.unpack(f"<{usable}h", pcm24k_bytes[: usable * 2])
    out = bytearray(usable // 3)
    idx = 0
    for i in range(0, usable, 3):
        avg = (samples[i] + samples[i + 1] + samples[i + 2]) // 3
        out[idx] = _linear_to_ulaw_byte(avg)
        idx += 1
    return bytes(out)


# ---------------------------------------------------------------------------
# Phone-Number -> Customer / Account Resolver
# ---------------------------------------------------------------------------
def normalize_phone_last10(phone: str | None) -> str:
    digits = re.sub(r"\D+", "", phone or "")
    return digits[-10:] if len(digits) >= 10 else digits


def resolve_account_by_phone(session, phone_number: str | None) -> dict[str, Any] | None:
    """Resolve an incoming/outgoing phone number to a Customer and primary Account."""
    last10 = normalize_phone_last10(phone_number)
    if not last10:
        return None
    customers = list(session.scalars(select(Customer)))
    matched = None
    for c in customers:
        if normalize_phone_last10(c.customer_mobile_number) == last10:
            matched = c
            break
    if not matched:
        return None
    acc = session.scalar(
        select(Account)
        .where(Account.customer_id == matched.customer_id)
        .order_by(Account.created_at.desc())
    )
    if not acc:
        return None
    return {
        "customer_id": matched.customer_id,
        "customer_name": matched.customer_full_name,
        "mobile": matched.customer_mobile_number,
        "account_id": acc.account_id,
        "program_id": acc.program_id,
    }


def twilio_config_status(base_url: str = "") -> dict[str, Any]:
    """Return non-secret Twilio configuration readiness and webhook URLs."""
    sid = bool(os.getenv("TWILIO_ACCOUNT_SID"))
    tok = bool(os.getenv("TWILIO_AUTH_TOKEN"))
    num = os.getenv("TWILIO_PHONE_NUMBER") or ""
    pub = (os.getenv("PUBLIC_BASE_URL") or base_url).rstrip("/")
    ws_base = pub.replace("https://", "wss://").replace("http://", "ws://") if pub else ""
    return {
        "provider": "twilio_media_streams",
        "configured": bool(sid and tok and num),
        "has_account_sid": sid,
        "has_auth_token": tok,
        "from_number": num or None,
        "public_base_url": pub or None,
        "webhooks": {
            "inbound_voice_url": f"{pub}/api/cms/v1/telephony/twilio/inbound" if pub else "/api/cms/v1/telephony/twilio/inbound",
            "media_stream_wss": f"{ws_base}/api/cms/v1/telephony/twilio/stream" if ws_base else "/api/cms/v1/telephony/twilio/stream",
            "status_callback_url": f"{pub}/api/cms/v1/telephony/twilio/status" if pub else "/api/cms/v1/telephony/twilio/status",
            "outbound_trigger_url": f"{pub}/api/cms/v1/telephony/twilio/outbound" if pub else "/api/cms/v1/telephony/twilio/outbound",
        },
        "live_model": ADK_LIVE_MODEL,
        "gemini_ready": has_gemini_api_key(),
    }


async def initiate_twilio_outbound_call(
    *,
    to_number: str,
    account_id: str,
    mode: str = "OUTBOUND_PRE_DUE_REMINDER",
    task_id: str | None = None,
    public_base_url: str | None = None,
) -> dict[str, Any]:
    """Place a real outbound call via Twilio Programmable Voice REST API."""
    sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
    tok = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    from_num = os.getenv("TWILIO_PHONE_NUMBER", "").strip()
    pub = (public_base_url or os.getenv("PUBLIC_BASE_URL", "")).rstrip("/")
    if not (sid and tok and from_num and pub):
        return {
            "ok": False,
            "error": "TWILIO_NOT_CONFIGURED",
            "message": (
                "Set TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_PHONE_NUMBER, and "
                "PUBLIC_BASE_URL (e.g. ngrok/Cloud Run HTTPS URL) in .env to place real outbound calls."
            ),
        }

    qs = f"account_id={account_id}&mode={mode.upper()}"
    if task_id:
        qs += f"&task_id={task_id}"
    twiml_url = f"{pub}/api/cms/v1/telephony/twilio/inbound?{qs}"
    status_url = f"{pub}/api/cms/v1/telephony/twilio/status"

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json",
            auth=(sid, tok),
            data={
                "To": to_number,
                "From": from_num,
                "Url": twiml_url,
                "StatusCallback": status_url,
                "StatusCallbackEvent": ["initiated", "ringing", "answered", "completed"],
            },
        )
    if resp.status_code not in (200, 201):
        return {
            "ok": False,
            "error": "TWILIO_API_ERROR",
            "status_code": resp.status_code,
            "message": resp.text[:400],
        }
    data = resp.json()
    return {
        "ok": True,
        "call_sid": data.get("sid"),
        "status": data.get("status"),
        "to": to_number,
        "from": from_num,
        "account_id": account_id,
        "mode": mode.upper(),
        "task_id": task_id,
    }


# ---------------------------------------------------------------------------
# Twilio Media Streams Bidirectional WebSocket <-> Gemini Live API Bridge
# ---------------------------------------------------------------------------
async def run_twilio_media_stream(websocket: WebSocket) -> None:
    """Bridge Twilio Media Streams WebSocket to Google ADK + Gemini Live API."""
    await websocket.accept()
    stream_sid: str | None = None
    account_id: str | None = None
    mode_u = "INBOUND"
    task_id: str | None = None
    caller_phone: str | None = None
    vs_id: str | None = None

    # 1. Wait for Twilio 'start' event carrying customParameters
    try:
        while True:
            raw_text = await websocket.receive_text()
            evt = json.loads(raw_text)
            etype = evt.get("event")
            if etype == "connected":
                continue
            if etype == "start":
                start = evt.get("start") or {}
                stream_sid = start.get("streamSid") or evt.get("streamSid")
                custom = start.get("customParameters") or {}
                account_id = custom.get("account_id") or None
                mode_u = str(custom.get("mode") or "INBOUND").upper()
                task_id = custom.get("task_id") or None
                caller_phone = custom.get("caller_phone") or None
                if not account_id and caller_phone:
                    with session_scope() as s:
                        resolved = resolve_account_by_phone(s, caller_phone)
                        if resolved:
                            account_id = resolved["account_id"]
                break
            if etype == "stop":
                return
    except (WebSocketDisconnect, json.JSONDecodeError):
        return

    if not account_id:
        await websocket.close(code=4404)
        return

    vs_id, agent_code = await asyncio.to_thread(
        _ensure_voice_session,
        account_id,
        session_id=None,
        mode=mode_u,
        channel="TELEPHONY",
        task_id=task_id,
    )
    tok_sid = CURRENT_VOICE_SESSION_ID.set(vs_id)
    tok_agent = CURRENT_AGENT_CODE.set(agent_code)
    tok_ver = CURRENT_CALLER_VERIFIED.set(True)  # ANI-matched caller on registered mobile
    tok_acc = CURRENT_ACCOUNT_ID.set(account_id)

    try:
        if not has_gemini_api_key():
            # Deterministic offline fallback for testing Twilio WS without live Gemini key
            await asyncio.to_thread(
                _append_voice_turn_sync,
                vs_id,
                "SYSTEM",
                f"Twilio stream {stream_sid} connected (local fallback; GEMINI_API_KEY not set).",
            )
            while True:
                raw_text = await websocket.receive_text()
                evt = json.loads(raw_text)
                if evt.get("event") == "stop":
                    break
                if evt.get("event") == "text" and evt.get("text"):
                    res = await run_agent_turn(
                        account_id,
                        evt["text"],
                        session_id=vs_id,
                        mode=mode_u,
                        task_id=task_id,
                        caller_verified=True,
                    )
                    await websocket.send_json({"event": "transcript", "text": res["reply"], "session_id": vs_id})
            return

        agent = _build_agent(mode_u, live=True)
        runner = Runner(agent=agent, app_name=ADK_APP_NAME, session_service=_SESSION_SERVICE)
        policy_brief = await asyncio.to_thread(build_program_policy_brief, account_id)
        task_brief = await asyncio.to_thread(build_outbound_task_brief, task_id) if task_id else ""
        # Phone calls open in the customer's saved language.
        from agents.gateway import DEFAULT_GATEWAY
        from cms.domain import languages as _languages

        lang = await asyncio.to_thread(DEFAULT_GATEWAY.session_language, account_id, vs_id)
        await _SESSION_SERVICE.create_session(
            app_name=ADK_APP_NAME,
            user_id=account_id,
            session_id=vs_id,
            state={
                "account_id": account_id,
                "program_policy_brief": policy_brief,
                "outbound_task_brief": task_brief,
                "is_live_voice": True,
                "language": lang,
            },
        )
        queue = LiveRequestQueue()
        from agents.config import build_live_speech_config

        run_config = RunConfig(
            streaming_mode=StreamingMode.BIDI,
            response_modalities=["AUDIO"],
            speech_config=build_live_speech_config(_languages.get(lang).speech_code),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )

        async def _twilio_to_gemini():
            try:
                while True:
                    raw_text = await websocket.receive_text()
                    evt = json.loads(raw_text)
                    etype = evt.get("event")
                    if etype == "stop":
                        queue.close()
                        break
                    if etype == "media":
                        payload_b64 = (evt.get("media") or {}).get("payload")
                        if payload_b64:
                            ulaw = base64.b64decode(payload_b64)
                            pcm16k = ulaw_8k_to_pcm16_16k(ulaw)
                            if pcm16k:
                                queue.send_realtime(
                                    types.Blob(data=pcm16k, mime_type="audio/pcm;rate=16000")
                                )
            except (WebSocketDisconnect, json.JSONDecodeError):
                queue.close()

        async def _gemini_to_twilio():
            in_buf: list[str] = []
            out_buf: list[str] = []
            async for event in runner.run_live(
                user_id=account_id,
                session_id=vs_id,
                live_request_queue=queue,
                run_config=run_config,
            ):
                if getattr(event, "interrupted", False) and stream_sid:
                    # Barge-in: immediately clear Twilio's outbound audio buffer
                    await websocket.send_json({"event": "clear", "streamSid": stream_sid})

                in_tr = getattr(event, "input_transcription", None)
                if in_tr and getattr(in_tr, "text", None):
                    in_buf.append(in_tr.text)
                    if getattr(in_tr, "finished", False):
                        txt = "".join(in_buf).strip()
                        in_buf.clear()
                        if txt:
                            await asyncio.to_thread(_append_voice_turn_sync, vs_id, "CUSTOMER", txt)

                out_tr = getattr(event, "output_transcription", None)
                if out_tr and getattr(out_tr, "text", None):
                    out_buf.append(out_tr.text)
                    if getattr(out_tr, "finished", False):
                        txt = "".join(out_buf).strip()
                        out_buf.clear()
                        if txt:
                            await asyncio.to_thread(_append_voice_turn_sync, vs_id, "AGENT", txt)

                if event.content and event.content.parts:
                    for part in event.content.parts:
                        if getattr(part, "inline_data", None) and part.inline_data.data and stream_sid:
                            ulaw8k = pcm16_24k_to_ulaw_8k(part.inline_data.data)
                            if ulaw8k:
                                await websocket.send_json({
                                    "event": "media",
                                    "streamSid": stream_sid,
                                    "media": {"payload": base64.b64encode(ulaw8k).decode("ascii")},
                                })
                        if getattr(part, "function_response", None):
                            fr = part.function_response
                            resp_obj = fr.response if isinstance(fr.response, dict) else {"result": fr.response}
                            sr_id = resp_obj.get("service_request_id")
                            summary_txt = f"[TOOL {fr.name}]" + (f" created {sr_id}" if sr_id else "")
                            await asyncio.to_thread(_append_voice_turn_sync, vs_id, "SYSTEM", summary_txt)

                if getattr(event, "turn_complete", False):
                    if in_buf:
                        txt = "".join(in_buf).strip()
                        in_buf.clear()
                        if txt:
                            await asyncio.to_thread(_append_voice_turn_sync, vs_id, "CUSTOMER", txt)
                    if out_buf:
                        txt = "".join(out_buf).strip()
                        out_buf.clear()
                        if txt:
                            await asyncio.to_thread(_append_voice_turn_sync, vs_id, "AGENT", txt)

        up = asyncio.create_task(_twilio_to_gemini())
        down = asyncio.create_task(_gemini_to_twilio())
        try:
            done, pending = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
            queue.close()
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            queue.close()
    except WebSocketDisconnect:
        pass
    finally:
        if vs_id:
            await asyncio.to_thread(_close_voice_session_sync, vs_id)
        CURRENT_VOICE_SESSION_ID.reset(tok_sid)
        CURRENT_AGENT_CODE.reset(tok_agent)
        CURRENT_CALLER_VERIFIED.reset(tok_ver)
        CURRENT_ACCOUNT_ID.reset(tok_acc)
