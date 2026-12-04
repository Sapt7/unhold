"""Outbound Campaign Agents built with Google ADK:
1. Pre-Due Payment Reminder Agent (T-N days before Bill.payment_due_date)
2. Delinquency Collections & One-Time Settlement (OTS) Agent (bucket-driven)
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
    log_service_request,
    record_promise_to_pay,
)


def build_pre_due_reminder_agent(*, model: str | None = None) -> LlmAgent:
    return LlmAgent(
        name="pre_due_reminder_agent",
        model=model or ADK_TEXT_MODEL,
        description="Outbound agent calling customers N days before payment due date.",
        instruction=make_dynamic_instruction(
            "You are Unstop's Outbound Pre-Due Payment Reminder Agent.\n"
            "1. Politely remind the customer of their upcoming payment due date, Total Amount Due "
            "(TAD), and Minimum Amount Due (MAD) from the account/campaign context.\n"
            "2. Answer any bill or transaction questions using `answer_customer_query`.\n"
            "3. If the customer commits to paying on a specific date, call `record_promise_to_pay` "
            "with the task_id, ISO date, and amount in paise.\n"
            "4. Maintain RBI-compliant courteous tone at all times."
        ),
        tools=[
            get_account_overview,
            answer_customer_query,
            record_promise_to_pay,
            escalate_to_human_agent,
        ],
    )


def build_collections_ots_agent(*, model: str | None = None) -> LlmAgent:
    return LlmAgent(
        name="collections_ots_agent",
        model=model or ADK_TEXT_MODEL,
        description="Outbound delinquency collections & policy-gated OTS negotiation agent.",
        instruction=make_dynamic_instruction(
            "You are Unstop's Outbound Collections & One-Time Settlement (OTS) Agent.\n"
            "1. Follow the active program's CAMPAIGN_COLLECTIONS_OTS bucket playbook.\n"
            "2. For early buckets (BUCKET_1_29, BUCKET_30_59), seek full overdue or MAD payment "
            "and capture a Promise-to-Pay via `record_promise_to_pay`.\n"
            "3. For OTS-eligible accounts (typically BUCKET_60_89+ / DPD >= 60), if the customer "
            "expresses financial hardship and requests a settlement:\n"
            "   a. ALWAYS call `check_permissible_policy(account_id, 'ONE_TIME_SETTLEMENT', "
            "requested_amount_paise=<proposed_waiver_paise>)` FIRST.\n"
            "   b. Negotiate strictly within permitted policy slabs.\n"
            "   c. Once the customer agrees, call `log_service_request(account_id, "
            "'ONE_TIME_SETTLEMENT', reason=..., requested_amount_paise=<waiver_paise>)`.\n"
            "4. Never harass or threaten; follow RBI Fair Practices Code."
        ),
        tools=[
            get_account_overview,
            answer_customer_query,
            check_permissible_policy,
            log_service_request,
            record_promise_to_pay,
            escalate_to_human_agent,
        ],
    )
