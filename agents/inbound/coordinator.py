"""Inbound Coordinator & Specialist Sub-Agents built with Google ADK.

Hierarchy:
  inbound_coordinator (root LlmAgent)
   ├── query_specialist (28 read-only Core CMS queries)
   ├── request_specialist (policy pre-flight gate + 27 service requests)
   └── dispute_complaint_specialist (9 complaints & disputes)
"""
from __future__ import annotations

from google.adk.agents import LlmAgent

from agents.config import ADK_TEXT_MODEL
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
            "  * `query_specialist` for any informational question.\n"
            "  * `request_specialist` for any action or service request (including waivers, payment links, billing cycle change, loans, cards, statements, OTS).\n"
            "  * `dispute_complaint_specialist` for any dispute, fraud, or complaint.\n"
            "- Use `escalate_to_human_agent` if the customer explicitly asks for a human supervisor "
            "or if an issue cannot be resolved under policy.\n"
            "- If the customer mentions a death in the family, serious illness, hardship, someone "
            "pressuring them, or sounds distressed, call `flag_customer_vulnerability`, respond "
            "with empathy, do not sell or collect, and offer a human specialist.\n"
            "- A tool may answer LOW_CONFIDENCE: ask the customer to confirm in their own words "
            "before trying again. CUSTOMER_NEEDS_CARE: do not retry; offer a specialist.\n"
            "- Keep responses concise, accurate, and polite. All currency is INR."
        ),
        tools=[get_account_overview, flag_customer_vulnerability, escalate_to_human_agent],
        sub_agents=[query_specialist, request_specialist, dispute_specialist],
    )
