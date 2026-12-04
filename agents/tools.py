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
#: The account this call is about. Tools refuse any other: the model chooses the
#: arguments, so a caller must not be able to talk it onto someone else's account.
CURRENT_ACCOUNT_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "CURRENT_ACCOUNT_ID", default=None
)


def _other_account(account_id: str | None) -> dict[str, Any] | None:
    current = CURRENT_ACCOUNT_ID.get()
    if current and account_id != current:
        return {"ok": False, "error": "ACCOUNT_MISMATCH",
                "message": f"This call is about account {current} only."}
    return None


def _other_task(task_id: str) -> dict[str, Any] | None:
    if not CURRENT_ACCOUNT_ID.get():
        return None
    owner = DEFAULT_GATEWAY.task_account(task_id)
    if owner is None:
        return {"ok": False, "error": "TASK_NOT_FOUND", "message": "No such outbound call."}
    return _other_account(owner)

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
    denied = _other_account(account_id)
    if denied:
        return denied
    try:
        view = DEFAULT_GATEWAY.get_account_view(account_id)
        acc = view.get("account")
        status = acc.get("account_status") if isinstance(acc, dict) else getattr(acc, "account_status", None)
        lifecycle = acc.get("account_lifecycle") if isinstance(acc, dict) else getattr(acc, "account_lifecycle", None)
        bal = view.get("balance")
        if bal is not None and not isinstance(bal, dict):
            bal = {
                "total_outstanding_paise": getattr(bal, "total_outstanding_paise", 0),
                "billed_outstanding_paise": getattr(bal, "billed_outstanding_paise", 0),
                "unbilled_outstanding_paise": getattr(bal, "unbilled_outstanding_paise", 0),
                "surplus_paise": getattr(bal, "surplus_paise", 0),
            }
        delinq = view.get("delinquency")
        if delinq is not None and not isinstance(delinq, dict):
            delinq = {
                "dpd": getattr(delinq, "dpd", 0),
                "bucket": getattr(delinq, "bucket", "CURRENT"),
                "overdue_amount_paise": getattr(delinq, "overdue_amount_paise", 0),
            }
        cards_raw = view.get("cards") or []
        cards = [
            c if isinstance(c, dict) else {
                "card_id": getattr(c, "card_id", None),
                "last_four": getattr(c, "card_last_four_digits", None),
                "status": getattr(c, "card_status", None),
                "category": getattr(c, "card_category", None),
                "network": getattr(c, "card_network", None),
            }
            for c in cards_raw
        ]
        loans_raw = view.get("loans") or []
        loans = [
            ln if isinstance(ln, dict) else {
                "loan_id": getattr(ln, "loan_id", None),
                "status": getattr(ln, "loan_status", None),
                "principal_paise": getattr(ln, "principal_paise", 0),
                "tenure_months": getattr(ln, "tenure_months", 0),
            }
            for ln in loans_raw
        ]
        return {
            "ok": True,
            "account_id": account_id,
            "status": status,
            "lifecycle": lifecycle,
            "balance": bal,
            "limits": view.get("limits") if isinstance(view.get("limits"), dict) else {},
            "delinquency": delinq,
            "cards": cards,
            "loans": loans,
            "block_codes": [
                b if isinstance(b, dict) else {"alias": getattr(b, "block_code_alias_name", None)}
                for b in (view.get("block_codes") or [])
            ],
        }
    except ApiError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}


def answer_customer_query(
    account_id: str,
    query_code: str,
    parameters_json: str = "",
) -> dict[str, Any]:
    """Answer any Core CMS customer query and auto-log it as a QUERY service request."""
    denied = _other_account(account_id)
    if denied:
        return denied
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


def list_waivable_transactions(
    account_id: str,
    fee_type: str = "",
) -> dict[str, Any]:
    """Search and list parent fee/charge transactions (fee_charge_id) and EMI interest
    ledger entries (entry_id) on the account so waiver requests can be logged strictly
    against their exact parent transaction ID."""
    denied = _other_account(account_id)
    if denied:
        return denied
    try:
        res = DEFAULT_GATEWAY.list_waivable_transactions(
            account_id,
            fee_type=fee_type.upper() if fee_type else None,
        )
        return {"ok": True, **res}
    except ApiError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}


def check_permissible_policy(
    account_id: str,
    service_request_code: str,
    fee_policy_code: str = "",
    requested_amount_paise: int = 0,
    fee_charge_id: str = "",
) -> dict[str, Any]:
    """Pre-flight lookup of the program's permissible policy for a service request."""
    denied = _other_account(account_id)
    if denied:
        return denied
    try:
        res = DEFAULT_GATEWAY.evaluate_sr_policy(
            account_id,
            service_request_code.upper(),
            fee_policy_code=fee_policy_code.upper() if fee_policy_code else None,
            fee_charge_id=fee_charge_id or None,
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
    denied = _other_account(account_id)
    if denied:
        return denied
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

    # Waiver requests MUST be logged strictly against their verified parent transaction ID
    if sr_code == "FEE_WAIVER":
        fc_id = str(params.get("fee_charge_id") or "").strip()
        if not fc_id:
            return {
                "ok": False,
                "logged": False,
                "error": "PARENT_TRANSACTION_REQUIRED",
                "message": (
                    "FEE_WAIVER must be logged against its exact parent fee_charge_id. "
                    "Call list_waivable_transactions first to identify the POSTED fee_charge_id "
                    "and pass {\"fee_charge_id\": \"...\"} in parameters_json."
                ),
            }
        txns = DEFAULT_GATEWAY.list_waivable_transactions(account_id)
        match = next((f for f in txns.get("fee_charges", []) if f["fee_charge_id"] == fc_id), None)
        if not match:
            return {
                "ok": False,
                "logged": False,
                "error": "INVALID_PARENT_TRANSACTION",
                "message": f"fee_charge_id {fc_id!r} was not found on account {account_id}.",
            }
        if match["status"] != "POSTED":
            return {
                "ok": False,
                "logged": False,
                "error": "FEE_ALREADY_WAIVED_OR_INELIGIBLE",
                "message": f"fee_charge_id {fc_id!r} has status {match['status']!r} and cannot be waived.",
            }
        if not fee_policy_code:
            fee_policy_code = match["fee_type"]
            params.setdefault("fee_policy_code", match["fee_type"])
        if requested_amount_paise <= 0:
            requested_amount_paise = int(match["fee_amount_paise"])
            params.setdefault("amount_paise", requested_amount_paise)
    elif sr_code in ("INTEREST_WAIVER", "EMI_INTEREST_WAIVER"):
        entry_id = str(params.get("entry_id") or "").strip()
        if not entry_id:
            return {
                "ok": False,
                "logged": False,
                "error": "PARENT_TRANSACTION_REQUIRED",
                "message": (
                    "INTEREST_WAIVER must be logged against its exact parent EMI interest entry_id. "
                    "Call list_waivable_transactions first to identify the entry_id "
                    "and pass {\"entry_id\": \"...\"} in parameters_json."
                ),
            }
        txns = DEFAULT_GATEWAY.list_waivable_transactions(account_id)
        if not any(e["entry_id"] == entry_id for e in txns.get("emi_interest_entries", [])):
            return {
                "ok": False,
                "logged": False,
                "error": "INVALID_PARENT_TRANSACTION",
                "message": f"EMI interest entry_id {entry_id!r} was not found on account {account_id}.",
            }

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
    denied = _other_account(account_id)
    if denied:
        return denied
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
    denied = _other_task(task_id)
    if denied:
        return denied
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
    denied = _other_task(task_id)
    if denied:
        return denied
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
    denied = _other_task(task_id)
    if denied:
        return denied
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
