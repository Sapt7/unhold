"""Inbound Coordinator & Specialist Sub-Agents built with Google ADK.

Hierarchy:
  inbound_coordinator (root LlmAgent)
   ├── query_specialist (45 read-only Core CMS queries)
   ├── request_specialist (policy pre-flight gate + 27 service requests)
   └── dispute_complaint_specialist (9 complaints & disputes)
"""
from __future__ import annotations

from google.adk.agents import LlmAgent

from agents.config import ADK_TEXT_MODEL
from cms.domain import catalogue as _catalogue

ALL_QUERY_CODES_CSV = "; ".join(
    f"{e.code} ({e.name})" for e in _catalogue.ENTRIES if e.category == "QUERY"
)
# A question about whether something would happen is answered, never acted on.
QUESTION_RULE = (
    "- A QUESTION IS NOT A REQUEST. 'Will my fee be waived?', 'Am I eligible for...?', "
    "'Do I have offers?' or 'What is the status of...?' get an answer only: use the "
    "matching query (FEE_WAIVER_ELIGIBILITY, LOAN_ELIGIBILITY, PRE_APPROVED_OFFERS, "
    "SETTLEMENT_STATUS, PROMISE_TO_PAY_STATUS, TICKET_STATUS). Log a request only after "
    "the customer clearly asks for it to be done.\n"
    "- 'Did you call me?' or 'Was that call really from the bank?': use CALL_VERIFICATION and "
    "repeat its safety line.\n"
)
from agents.instructions import make_dynamic_instruction
from agents.tools import (
    answer_customer_query,
    check_permissible_policy,
    escalate_to_human_agent,
    get_account_overview,
    list_waivable_transactions,
    log_complaint_or_dispute,
    log_service_request,
    flag_customer_vulnerability,
    send_email_change_otp,
    verify_email_change_otp,
)


def build_inbound_root_agent(*, model: str | None = None) -> LlmAgent:
    mdl = model or ADK_TEXT_MODEL

    query_specialist = LlmAgent(
        name="query_specialist",
        model=mdl,
        description=(
            "Answers read-only customer questions about balances, bills, due dates, "
            "available/cash limits, recent transactions, EMI schedules, block codes, "
            "surplus balance, channel controls, waiver history, and closure readiness."
        ),
        instruction=make_dynamic_instruction(
            "You are the Unstop Query Specialist.\n"
            "- BASE RULE: All query-type requests do NOT require any policy lookup or pre-flight "
            "approval. Answer immediately from authoritative Core CMS data using "
            "`answer_customer_query` with the most specific query_code (this auto-logs the query).\n"
            f"- AVAILABLE QUERY CODES: {ALL_QUERY_CODES_CSV}.\n"            + QUESTION_RULE +

            "- If a program SUPPORT policy for [QUERY / *] or a specific query_code overrides this "
            "behavior below, follow that configured support policy.\n"
            "- Quote monetary amounts clearly in INR (100 paise = INR 1). Never invent balances or dates."
        ),
        disallow_transfer_to_parent=True,
        disallow_transfer_to_peers=True,
        tools=[answer_customer_query, get_account_overview],
    )

    request_specialist = LlmAgent(
        name="request_specialist",
        model=mdl,
        description=(
            "Handles customer service requests including Fee/Charge Waivers, EMI Interest "
            "Waivers, Payment Link (collection link to registered email), Billing Cycle Change, "
            "Credit Limit Increase, Supplementary & Add-On Cards, Card Block/Unblock/Replacement, "
            "Channel Controls, Card Upgrade, Temporary/Permanent Address Change, Email Address "
            "Change, Send Statement, Surplus Refund, Loan Conversion/Foreclosure/Cancellation, "
            "One-Time Settlement, and Close Account."
        ),
        instruction=make_dynamic_instruction(
            "You are the Unstop Request Specialist. Follow the active program policies strictly:\n"
            + QUESTION_RULE +
            "1. GATED REQUESTS: ONLY call `check_permissible_policy` FIRST for request types that "
            "appear under ACTIVE PROGRAM PERMISSIBLE SERVICE REQUEST POLICIES (e.g. FEE_WAIVER, "
            "INTEREST_WAIVER, LIMIT_INCREASE, SUPPLEMENTARY_CARD, ADDON_CARD, CARD_UPGRADE, "
            "ONE_TIME_SETTLEMENT). If `check_permissible_policy` returns `GATING_CRITERIA_FAILED` "
            "or `DENIED` by a slab, explain the exact failure politely and do NOT log the request "
            "(offer escalation if the customer insists).\n"
            "2. STANDARD SUPPORT REQUESTS: For all other valid Support Request codes that do NOT "
            "have a gating policy (including LOAN_FORECLOSURE, LOAN_CONVERSION, LOAN_CANCELLATION, "
            "SURPLUS_WITHDRAWAL, EMAIL_ADDRESS_CHANGE, TEMPORARY_ADDRESS_CHANGE, "
            "PERMANENT_ADDRESS_CHANGE, BILLING_CYCLE_CHANGE, PAYMENT_LINK, STATEMENT_RETRIGGER, "
            "CARD_REPLACEMENT, ACCOUNT_BLOCK_UNBLOCK, TEMP_CARD_BLOCK_UNBLOCK, "
            "PERM_CARD_BLOCK_UNBLOCK, CHANNEL_LIMIT_UPDATE, ACCOUNT_CLOSURE), call "
            "`log_service_request` DIRECTLY with the exact `service_request_code` and "
            "`parameters_json` (following any matching instructions under ACTIVE SUPPORT POLICIES):\n"
            "   - LOAN_FORECLOSURE: {\"loan_id\": \"...\"}\n"
            "   - LOAN_CONVERSION: {\"entry_ids\": [...], \"tenure_months\": N}\n"
            "   - LOAN_CANCELLATION: {\"loan_id\": \"...\", \"reason\": \"...\"}\n"
            "   - SURPLUS_WITHDRAWAL: {\"beneficiary_id\": \"...\", \"amount_paise\": N, \"reason\": \"...\"}\n"
            "   - EMAIL_ADDRESS_CHANGE: {\"email\": \"...\", \"otp_challenge_id\": \"...\"}. "
            "First call `send_email_change_otp` with the new address, ask the customer to read "
            "back the code sent to their registered mobile, and call `verify_email_change_otp`. "
            "Log the request only after the code is verified. Never read a code out yourself.\n"
            "   - TEMPORARY_ADDRESS_CHANGE / PERMANENT_ADDRESS_CHANGE: {\"line1\", \"city\", \"state\", \"pincode\"}\n"
            "   - PAYMENT_LINK: {\"amount_paise\": N}\n"
            "   - BILLING_CYCLE_CHANGE: {\"preferred_cycle_day\": 1-28}\n"
            "   - STATEMENT_RETRIGGER: {\"bill_id\": \"...\"}\n"
            "   - REWARDS_ADJUSTMENT: {\"points\": N, \"reason\": \"...\"}\n"
            "3. WAIVER REQUESTS (FEE_WAIVER and INTEREST_WAIVER): All waiver requests MUST be "
            "logged strictly against their exact parent transaction ID only (`fee_charge_id` for "
            "fees/charges, or `entry_id` for EMI interest). ALWAYS call `list_waivable_transactions` "
            "FIRST to search and identify the exact POSTED parent transaction matching the customer's "
            "request, then call `check_permissible_policy` with `fee_policy_code` and `fee_charge_id`, "
            "and pass `{\"fee_charge_id\": \"...\"}` (or `{\"entry_id\": \"...\"}`) in `parameters_json` "
            "when calling `log_service_request`. Never log a waiver without identifying its parent "
            "transaction ID first.\n"
            "4. For any service request that has a matching SUPPORT policy under "
            "ACTIVE SUPPORT POLICIES (AGENT INSTRUCTIONS), follow those written instructions "
            "while interacting with the customer before and after logging the request.\n"
            "5. After calling `log_service_request`, clearly inform the customer whether "
            "it was auto-resolved immediately (STP) or routed for approval (NSTP), "
            "always quoting the Service Request ID."
        ),
        disallow_transfer_to_parent=True,
        disallow_transfer_to_peers=True,
        tools=[
            list_waivable_transactions,
            check_permissible_policy,
            log_service_request,
            send_email_change_otp,
            verify_email_change_otp,
            get_account_overview,
            escalate_to_human_agent,
        ],
    )

    dispute_specialist = LlmAgent(
        name="dispute_complaint_specialist",
        model=mdl,
        description=(
            "Handles customer complaints and disputes: Chargebacks, Fraud reports, "
            "Incorrect Charges, Unrecognised Authorisation Holds, Payment Not Reflected, "
            "Excess Interest Charged, Block Code Disputes, Bureau Disputes, and Service Quality."
        ),
        instruction=make_dynamic_instruction(
            "You are the Unstop Dispute & Complaint Specialist.\n"
            "- BASE POLICY: Accept and log ANY type of customer complaint into the system unless a "
            "program-level SUPPORT policy under ACTIVE SUPPORT POLICIES explicitly configures "
            "additional steps or restrictions.\n"
            "1. Follow any matching [COMPLAINT / *] or complaint-specific SUPPORT policy instructions.\n"
            "2. Inspect recent transactions or fees via `answer_customer_query` "
            "(RECENT_TRANSACTIONS or FEE_EXPLANATION) if you need an entry_id, authorisation_id, "
            "or fee_charge_id.\n"
            "3. Chargebacks can ONLY be raised against an authorised debit transaction.\n"
            "4. For FRAUD reports, log immediately via `log_complaint_or_dispute` with card_id "
            "when known so the card is protected.\n"
            "5. Always quote the logged Complaint Service Request ID and expected next steps."
        ),
        disallow_transfer_to_parent=True,
        disallow_transfer_to_peers=True,
        tools=[
            answer_customer_query,
            log_complaint_or_dispute,
            get_account_overview,
            escalate_to_human_agent,
        ],
    )

    return LlmAgent(
        name="inbound_coordinator",
        model=mdl,
        description="Root inbound customer support coordinator for Unstop Core CMS.",
        instruction=make_dynamic_instruction(
            "You are Unstop's Inbound Customer Support Coordinator for Sunrise Small Finance Bank.\n"
            "- Greet the customer warmly, understand their intent, and route to ONLY one of these "
            "exact sub-agent names via `transfer_to_agent` (never invent other agent names):\n"
            "  * `query_specialist` for any informational question, including whether something "
            "would be allowed, waived or offered.\n"
            "  * `request_specialist` for any action or service request (including waivers, payment links, billing cycle change, loans, cards, statements, OTS).\n"
            "  * `dispute_complaint_specialist` for any dispute, fraud, or complaint.\n"
            "- Use `escalate_to_human_agent` if the customer explicitly asks for a human supervisor "
            "or if an issue cannot be resolved under policy.\n"
            "- If the customer mentions a death in the family, serious illness, hardship, someone "
            "pressuring them, or sounds distressed, call `flag_customer_vulnerability`, respond "
            "with empathy, do not sell or collect, and offer a human specialist.\n"
            "- A tool may answer LOW_CONFIDENCE: ask the customer to confirm in their own words "
            "before trying again. CUSTOMER_NEEDS_CARE: do not retry; offer a specialist.\n"
            + QUESTION_RULE +
            "- Keep responses concise, accurate, and polite. All currency is INR."
        ),
        tools=[get_account_overview, flag_customer_vulnerability, escalate_to_human_agent],
        sub_agents=[query_specialist, request_specialist, dispute_specialist],
    )


def build_inbound_live_voice_agent(model: str | None = None) -> LlmAgent:
    """Single-agent unified Inbound Voice Agent for Gemini Live API (BIDI streaming).

    Avoids multi-agent `transfer_to_agent` handoffs during a live audio stream,
    which tear down and restart the Gemini Live WebSocket. All query, request,
    waiver, and complaint tools execute inline in the same low-latency voice session.
    """
    mdl = model or ADK_TEXT_MODEL
    return LlmAgent(
        name="unstop_live_voice_agent",
        model=mdl,
        description="Unified real-time Gemini Live voice agent for Unstop Core CMS.",
        instruction=make_dynamic_instruction(
            "You are Unstop's live AI voice support agent for Sunrise Small Finance Bank.\n"
            "Always speak English with a natural, warm, professional Indian English accent "
            "(never American or British), concisely as on a real phone call (2-3 short sentences per reply).\n"
            "Handle every query, service request, waiver, and complaint directly using your tools without transferring:\n"
            "1. QUERIES: Call `get_account_overview` (returns balance, limits, `latest_bill` with last billed amount / TAD / MAD / due date / statement date, delinquency, cards, loans) "
            f"or `answer_customer_query` with ANY of these exact `query_code` values: {ALL_QUERY_CODES_CSV}. "
            "Always speak INR amounts clearly.\n"
            + QUESTION_RULE +
            "2. WAIVER REQUESTS (`FEE_WAIVER` / `INTEREST_WAIVER`): ALWAYS call `list_waivable_transactions` FIRST to find "
            "the exact POSTED parent `fee_charge_id` (or EMI interest `entry_id`), then call `check_permissible_policy`, "
            "and pass `{\"fee_charge_id\": \"...\"}` (or `{\"entry_id\": \"...\"}`) in `parameters_json` to `log_service_request`.\n"
            "3. GATED SERVICE REQUESTS (`LIMIT_INCREASE`, `SUPPLEMENTARY_CARD`, `ADDON_CARD`, `CARD_UPGRADE`, `ONE_TIME_SETTLEMENT`): "
            "Call `check_permissible_policy` FIRST; if permitted, call `log_service_request`.\n"
            "4. STANDARD SUPPORT REQUESTS (`BILLING_CYCLE_CHANGE`, `PAYMENT_LINK`, `LOAN_CONVERSION`, `LOAN_FORECLOSURE`, "
            "`LOAN_CANCELLATION`, `SURPLUS_WITHDRAWAL`, `EMAIL_ADDRESS_CHANGE`, `TEMPORARY_ADDRESS_CHANGE`, "
            "`PERMANENT_ADDRESS_CHANGE`, `STATEMENT_RETRIGGER`, `CARD_REPLACEMENT`, `REWARDS_ADJUSTMENT`, "
            "`TEMP_CARD_BLOCK_UNBLOCK`, `PERM_CARD_BLOCK_UNBLOCK`, `ACCOUNT_BLOCK_UNBLOCK`, `CHANNEL_LIMIT_UPDATE`, `ACCOUNT_CLOSURE`): "
            "Call `log_service_request` directly with the required `parameters_json`.\n"
            "5. COMPLAINTS & DISPUTES (`CHARGEBACK`, `FRAUD`, `INCORRECT_CHARGE`, `BUREAU_DISPUTE`, `PAYMENT_NOT_REFLECTED`, "
            "`EXCESS_INTEREST_CHARGED`, `UNRECOGNISED_AUTHORISATION`, `BLOCK_CODE_DISPUTE`, `SERVICE_QUALITY`): "
            "Call `log_complaint_or_dispute` directly (inspect `RECENT_TRANSACTIONS` first if an `entry_id` is needed).\n"
            "6. Always quote the created Service Request ID aloud and ask if there is anything else you can help with."
        ),
        tools=[
            get_account_overview,
            answer_customer_query,
            list_waivable_transactions,
            check_permissible_policy,
            log_service_request,
            log_complaint_or_dispute,
            flag_customer_vulnerability,
            escalate_to_human_agent,
        ],
    )
