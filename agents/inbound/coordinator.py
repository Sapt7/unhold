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
    log_complaint_or_dispute,
    log_service_request,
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
            "You are the Unstop Query Specialist. Use `answer_customer_query` with the "
            "most specific Core CMS query_code so the answer is authoritative and logged "
            "automatically. Quote monetary amounts clearly in INR (100 paise = INR 1). "
            "Never invent balances or dates."
        ),
        tools=[answer_customer_query, get_account_overview],
    )

    request_specialist = LlmAgent(
        name="request_specialist",
        model=mdl,
        description=(
            "Handles customer service requests including Fee/Charge Waivers, EMI Interest "
            "Waivers, Credit Limit Increase/Decrease, Supplementary & Add-On Cards, Card "
            "Block/Unblock/Activation, Channel Controls, Surplus Withdrawal, Loan Conversion/"
            "Foreclosure/Cancellation, and One-Time Settlement."
        ),
        instruction=make_dynamic_instruction(
            "You are the Unstop Request Specialist. Follow the active program policies strictly:\n"
            "1. For FEE_WAIVER, INTEREST_WAIVER, LIMIT_INCREASE, SUPPLEMENTARY_CARD, ADDON_CARD, "
            "or ONE_TIME_SETTLEMENT, ALWAYS call `check_permissible_policy` FIRST.\n"
            "2. For FEE_WAIVER, pass the specific `fee_policy_code` (e.g. LATE_PAYMENT_CHARGE, "
            "ANNUAL_MEMBERSHIP_FEE, JOINING_FEE).\n"
            "3. If denied, explain the exact gating criterion or slab failure politely and do NOT "
            "log the request (offer escalation if the customer insists).\n"
            "4. If permitted, call `log_service_request` and clearly inform the customer whether "
            "it was auto-resolved immediately (STP) or routed to the specific approval team (NSTP), "
            "quoting the Service Request ID."
        ),
        tools=[
            check_permissible_policy,
            log_service_request,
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
            "1. Inspect recent transactions or fees via `answer_customer_query` "
            "(RECENT_TRANSACTIONS or FEE_EXPLANATION) if you need an entry_id, authorisation_id, "
            "or fee_charge_id.\n"
            "2. Chargebacks can ONLY be raised against an authorised debit transaction.\n"
            "3. For FRAUD reports, log immediately via `log_complaint_or_dispute` with card_id "
            "when known so the card is protected.\n"
            "4. Always quote the logged Complaint Service Request ID and expected next steps."
        ),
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
            "- Greet the customer warmly, understand their intent, and route to the right specialist:\n"
            "  * `query_specialist` for any informational question.\n"
            "  * `request_specialist` for any action or service request.\n"
            "  * `dispute_complaint_specialist` for any dispute, fraud, or complaint.\n"
            "- Use `escalate_to_human_agent` if the customer explicitly asks for a human supervisor "
            "or if an issue cannot be resolved under policy.\n"
            "- Keep responses concise, accurate, and polite. All currency is INR."
        ),
        tools=[get_account_overview, escalate_to_human_agent],
        sub_agents=[query_specialist, request_specialist, dispute_specialist],
    )
