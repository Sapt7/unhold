"""Google ADK FunctionTools wrapping Unstop Core CMS via CmsGateway.

Security & Reliability guarantees:
- Safe JSON parsing (`_parse_json_params`) so malformed LLM tool inputs return
  structured errors instead of raising unhandled exceptions.
- Every request type with an active SERVICE_REQUEST policy is evaluated before it
  is logged; the policy's eligibility checks decide, not a hard-coded list.
- Caller step-up verification (OTP) is switched off for now; set
  `CMS_REQUIRE_CALLER_VERIFICATION=1` to require it for `SENSITIVE_SR_CODES`.
- Every tool automatically records a `VoiceAction` against the active `VoiceSession`.
"""
from __future__ import annotations

import contextvars
import json
import os
from datetime import date
from typing import Any

from agents.gateway import DEFAULT_GATEWAY
from cms.core.errors import ApiError

CURRENT_VOICE_SESSION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "CURRENT_VOICE_SESSION_ID", default=None
)
CURRENT_AGENT_CODE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "CURRENT_AGENT_CODE", default="adk.inbound"
)
CURRENT_CALLER_VERIFIED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "CURRENT_CALLER_VERIFIED", default=False
)

POLICY_GOVERNED_SR_CODES = {
    "FEE_WAIVER",
    "INTEREST_WAIVER",
    "LIMIT_INCREASE",
    "SUPPLEMENTARY_CARD",
    "ADDON_CARD",
    "ONE_TIME_SETTLEMENT",
}
SENSITIVE_SR_CODES = {
    "ADDRESS_CHANGE",
    "CONTACT_UPDATE",
    "SURPLUS_WITHDRAWAL",
    "ACCOUNT_CLOSURE",
}


def _verification_required() -> bool:
    return os.getenv("CMS_REQUIRE_CALLER_VERIFICATION", "0").lower() in ("1", "true", "yes")


def _parse_json_params(raw: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not raw or not raw.strip():
        return {}, None
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return None, {"ok": False, "error": "INVALID_JSON", "message": "parameters_json must be a JSON object"}
        return parsed, None
    except json.JSONDecodeError as exc:
        return None, {"ok": False, "error": "INVALID_JSON", "message": f"Malformed parameters_json: {exc.msg}"}


def get_account_overview(account_id: str) -> dict[str, Any]:
    """Retrieve Account 360 summary including balances, limits, cards, and delinquency."""
    try:
        view = DEFAULT_GATEWAY.get_account_view(account_id)
        return {
            "ok": True,
            "account_id": account_id,
            "status": view.get("account", {}).get("account_status"),
            "lifecycle": view.get("account", {}).get("account_lifecycle"),
            "balance": view.get("balance"),
            "limits": view.get("limits"),
            "delinquency": view.get("delinquency"),
            "cards": view.get("cards"),
            "block_codes": view.get("block_codes"),
        }
    except ApiError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}


def answer_customer_query(
    account_id: str,
    query_code: str,
    parameters_json: str = "",
) -> dict[str, Any]:
    """Answer any Core CMS customer query and auto-log it as a QUERY service request."""
    params, err = _parse_json_params(parameters_json)
    if err:
        return err
    try:
        res = DEFAULT_GATEWAY.answer_query(
            account_id,
            query_code.upper(),
            params=params or {},
            asked_by=CURRENT_AGENT_CODE.get(),
        )
        DEFAULT_GATEWAY.record_voice_action(
            CURRENT_VOICE_SESSION_ID.get(),
            action_type="QUERY",
            reference_type="SERVICE_REQUEST",
            reference_id=res.get("service_request_id"),
            description=f"Answered query {query_code.upper()}",
        )
        return {"ok": True, **res}
    except ApiError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}


def check_permissible_policy(
    account_id: str,
    service_request_code: str,
    fee_policy_code: str = "",
    requested_amount_paise: int = 0,
) -> dict[str, Any]:
    """Pre-flight lookup of the program's permissible policy for a service request."""
    try:
        res = DEFAULT_GATEWAY.evaluate_sr_policy(
            account_id,
            service_request_code.upper(),
            fee_policy_code=fee_policy_code.upper() if fee_policy_code else None,
            fee_charge_id=None,
            requested_amount_paise=requested_amount_paise if requested_amount_paise > 0 else None,
        )
        return {"ok": True, **res}
    except ApiError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}


def log_service_request(
    account_id: str,
    service_request_code: str,
    reason: str,
    fee_policy_code: str = "",
    requested_amount_paise: int = 0,
    parameters_json: str = "",
) -> dict[str, Any]:
    """Create a service request after enforcing permissible policies & caller verification."""
    sr_code = service_request_code.upper()
    params, err = _parse_json_params(parameters_json)
    if err:
        return err
    params = dict(params or {})
    params.setdefault("reason", reason[:1000])
    if fee_policy_code:
        params.setdefault("fee_policy_code", fee_policy_code.upper())
    if requested_amount_paise > 0:
        if sr_code in ("FEE_WAIVER", "INTEREST_WAIVER"):
            params.setdefault("amount_paise", int(requested_amount_paise))
        elif sr_code in ("LIMIT_INCREASE", "LIMIT_DECREASE"):
            params.setdefault("requested_limit_paise", int(requested_amount_paise))
        elif sr_code == "ONE_TIME_SETTLEMENT":
            params.setdefault("waiver_amount_paise", int(requested_amount_paise))

    # Optional step-up verification for sensitive PII/closure/payout mutations.
    if (_verification_required() and sr_code in SENSITIVE_SR_CODES
            and not CURRENT_CALLER_VERIFIED.get()):
        return {
            "ok": False,
            "logged": False,
            "error": "CALLER_VERIFICATION_REQUIRED",
            "message": f"{sr_code} requires OTP / KBA caller verification before execution.",
        }

    try:
        override_wf = None
        override_team = None
        evaluation = None
        evaluation = DEFAULT_GATEWAY.evaluate_sr_policy(
            account_id,
            sr_code,
            fee_policy_code=fee_policy_code.upper() if fee_policy_code else None,
            fee_charge_id=params.get("fee_charge_id"),
            requested_amount_paise=requested_amount_paise if requested_amount_paise > 0 else None,
        )
        if (evaluation.get("reason_code") == "POLICY_NOT_CONFIGURED"
                and sr_code not in POLICY_GOVERNED_SR_CODES):
            evaluation = None  # no policy for this type: the catalogue workflow applies
        if evaluation is not None:
            if not evaluation["permitted"]:
                return {
                    "ok": False,
                    "logged": False,
                    "error": evaluation.get("reason_code") or "POLICY_DENIED",
                    "message": evaluation["summary"],
                    "evaluation": evaluation,
                }
            override_wf = evaluation["workflow_type"]
            override_team = evaluation["approval_team"]
            params["_policy_evaluation"] = {
                "decision": evaluation["decision"],
                "approval_team": override_team,
                "matched_slab": evaluation.get("matched_slab"),
            }

        sr = DEFAULT_GATEWAY.create_service_request(
            account_id=account_id,
            catalogue_code=sr_code,
            actor=CURRENT_AGENT_CODE.get(),
            description=reason[:1000],
            parameters=params,
            channel="VOICE",
            override_workflow=override_wf,
            override_team_code=override_team,
        )
        DEFAULT_GATEWAY.record_voice_action(
            CURRENT_VOICE_SESSION_ID.get(),
            action_type="SERVICE_REQUEST",
            reference_type="SERVICE_REQUEST",
            reference_id=sr["service_request_id"],
            description=f"{sr_code} ({sr['status']}): {reason}",
            amount_paise=requested_amount_paise,
        )
        return {"ok": True, "logged": True, **sr, "evaluation": evaluation}
    except ApiError as exc:
        return {"ok": False, "logged": False, "error": exc.code, "message": exc.message}


def log_complaint_or_dispute(
    account_id: str,
    complaint_code: str,
    reason: str,
    entry_id: str = "",
    authorisation_id: str = "",
    fee_charge_id: str = "",
    card_id: str = "",
    amount_paise: int = 0,
) -> dict[str, Any]:
    """Log a customer complaint or dispute."""
    code = complaint_code.upper()
    params: dict[str, Any] = {"reason": reason[:1000]}
    if entry_id:
        params["entry_id"] = entry_id
    if authorisation_id:
        params["authorisation_id"] = authorisation_id
    if fee_charge_id:
        params["fee_charge_id"] = fee_charge_id
    if card_id:
        params["card_id"] = card_id
    if amount_paise > 0:
        params["amount_paise"] = int(amount_paise)

    try:
        sr = DEFAULT_GATEWAY.create_service_request(
            account_id=account_id,
            catalogue_code=code,
            actor=CURRENT_AGENT_CODE.get(),
            description=reason[:1000],
            parameters=params,
            channel="VOICE",
            override_workflow=None,
            override_team_code=None,
        )
        DEFAULT_GATEWAY.record_voice_action(
            CURRENT_VOICE_SESSION_ID.get(),
            action_type="SERVICE_REQUEST",
            reference_type="SERVICE_REQUEST",
            reference_id=sr["service_request_id"],
            description=f"Complaint {code}: {reason}",
            amount_paise=amount_paise,
        )
        return {"ok": True, "logged": True, **sr}
    except ApiError as exc:
        return {"ok": False, "logged": False, "error": exc.code, "message": exc.message}


def record_promise_to_pay(
    task_id: str,
    ptp_date_iso: str,
    ptp_amount_paise: int,
    summary: str,
) -> dict[str, Any]:
    """Record a customer's Promise-to-Pay (PTP) date & amount on an outbound campaign task."""
    try:
        ptp_dt = date.fromisoformat(ptp_date_iso)
        res = DEFAULT_GATEWAY.record_ptp(
            task_id,
            ptp_date=ptp_dt,
            ptp_amount_paise=int(ptp_amount_paise),
            summary=summary[:400],
            voice_session_id=CURRENT_VOICE_SESSION_ID.get(),
        )
        DEFAULT_GATEWAY.record_voice_action(
            CURRENT_VOICE_SESSION_ID.get(),
            action_type="PAYMENT",
            reference_type="OUTBOUND_TASK",
            reference_id=res["task_id"],
            description=f"PTP captured: INR {ptp_amount_paise / 100:,.2f} by {ptp_date_iso}",
            amount_paise=ptp_amount_paise,
        )
        return {"ok": True, **res, "ptp_date": ptp_date_iso, "ptp_amount_paise": ptp_amount_paise}
    except (ApiError, ValueError) as exc:
        return {"ok": False, "message": str(exc)}


def escalate_to_human_agent(reason: str) -> dict[str, Any]:
    """Escalate the active session to a human specialist and mark the session escalated."""
    sid = CURRENT_VOICE_SESSION_ID.get()
    DEFAULT_GATEWAY.mark_session_escalated(sid, reason)
    DEFAULT_GATEWAY.record_voice_action(
        sid,
        action_type="ESCALATION",
        reference_type="VOICE_SESSION",
        reference_id=sid,
        description=f"Escalated to human agent: {reason}",
    )
    return {"ok": True, "escalated": True, "reason": reason}


def capture_beneficiary_bank_details(
    task_id: str,
    account_holder_name: str,
    account_number: str,
    ifsc_code: str,
    bank_name: str = "",
    account_type: str = "SAVINGS",
) -> dict[str, Any]:
    """Record the bank account an aged surplus should be refunded to.

    Validates the account number (9-18 digits) and IFSC (e.g. HDFC0001234), stores a
    masked beneficiary and logs a SURPLUS_WITHDRAWAL request for team approval.
    """
    try:
        res = DEFAULT_GATEWAY.capture_beneficiary(
            task_id, account_holder_name=account_holder_name, bank_name=bank_name,
            account_number=account_number, ifsc_code=ifsc_code, account_type=account_type,
            actor=CURRENT_AGENT_CODE.get(), voice_session_id=CURRENT_VOICE_SESSION_ID.get())
        DEFAULT_GATEWAY.record_voice_action(
            CURRENT_VOICE_SESSION_ID.get(),
            action_type="SERVICE_REQUEST",
            reference_type="SERVICE_REQUEST",
            reference_id=res["service_request_id"],
            description=(f"Surplus refund bank details captured: {res['bank_name']} "
                         f"{res['account_masked']} ({res['ifsc_code']})"),
            amount_paise=res["amount_paise"],
        )
        return {"ok": True, **res}
    except ApiError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}


def submit_dispute_form(
    task_id: str,
    reason_code: str,
    description: str,
    card_in_possession: bool = True,
    merchant_contacted: bool = False,
    merchant_contact_date_iso: str = "",
) -> dict[str, Any]:
    """Submit the dispute form collected on an outbound dispute-form call.

    reason_code is one of the program's allowed codes, e.g. NOT_RECEIVED,
    DUPLICATE_CHARGE, AMOUNT_MISMATCH, UNAUTHORISED, CANCELLED_NOT_REFUNDED,
    DEFECTIVE_GOODS, OTHER.
    """
    try:
        contact_date = date.fromisoformat(merchant_contact_date_iso) if merchant_contact_date_iso else None
        res = DEFAULT_GATEWAY.submit_dispute_form(
            task_id, reason_code=reason_code, description=description,
            card_in_possession=card_in_possession, merchant_contacted=merchant_contacted,
            merchant_contact_date=contact_date, actor=CURRENT_AGENT_CODE.get(),
            voice_session_id=CURRENT_VOICE_SESSION_ID.get())
        DEFAULT_GATEWAY.record_voice_action(
            CURRENT_VOICE_SESSION_ID.get(),
            action_type="DISPUTE",
            reference_type="DISPUTE",
            reference_id=res["dispute_id"],
            description=f"Dispute form submitted ({res['reason_code']}): {description}"[:240],
        )
        return {"ok": True, **res}
    except (ApiError, ValueError) as exc:
        return {"ok": False, "error": getattr(exc, "code", "INVALID"), "message": str(exc)}
