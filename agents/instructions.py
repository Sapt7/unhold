"""Dynamic program-scoped instruction compiler for Google ADK agents.

Compiles live program policies from Unstop Core CMS (FEE, LOAN, BILL,
DELINQUENCY, SERVICE_REQUEST, CAMPAIGN) into structured instructions so
changing a policy in the Simulator immediately updates agent behavior.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from cms.core.db import session_scope
from cms.models import Account, Customer, OutboundCampaignTask, Policy, Program
from cms.services.policy import PolicyEngine


def build_program_policy_brief(account_id: str) -> str:
    """Compile the active program's policies into a concise agent prompt brief."""
    with session_scope() as session:
        acc = session.get(Account, account_id)
        if not acc:
            return "No active account context loaded."
        prog = session.get(Program, acc.program_id)
        cust = session.get(Customer, acc.customer_id)
        engine = PolicyEngine(session)

        lines: list[str] = [
            f"Customer: {cust.customer_full_name if cust else acc.customer_id} (Account ID: {acc.account_id})",
            f"Program: {prog.program_name if prog else acc.program_id} ({prog.programme_code if prog else ''})",
            f"Interest-Free Days: {prog.interest_free_days if prog else 0} | Grace Days: {prog.grace_days if prog else 0} | GST: {((prog.gst_bp if prog else 1800) / 100):.2f}%",
            "",
            "ACTIVE PROGRAM PERMISSIBLE SERVICE REQUEST POLICIES:",
        ]

        # Each policy is compiled by the same function the console previews, so what
        # an operator sees in the policy's eligibility section is what the agent reads.
        from cms.services.agent_brief import brief_for

        sr_policies = engine.with_category(acc.program_id, "SERVICE_REQUEST")
        for p in sr_policies:
            lines.append(brief_for(p.policy_category, p.rules or {},
                                   policy_name=p.policy_name, policy_code=p.policy_code)["text"])
            lines.append("")

        camp_policies = engine.with_category(acc.program_id, "CAMPAIGN")
        if camp_policies:
            lines.append("ACTIVE OUTBOUND CAMPAIGN POLICIES:")
            for cp in camp_policies:
                lines.append(brief_for(cp.policy_category, cp.rules or {},
                                       policy_name=cp.policy_name,
                                       policy_code=cp.policy_code)["text"])
                lines.append("")

        support_policies = engine.with_category(acc.program_id, "SUPPORT")
        if support_policies:
            # A Support Policy is accessible to agents ONLY after both the Support Policy
            # itself AND its tagged Deterministic Policy have been checker-approved (ACTIVE).
            active_det_codes = {
                p.policy_code
                for p in session.scalars(
                    select(Policy).where(
                        Policy.program_id == acc.program_id,
                        Policy.policy_category != "SUPPORT",
                        Policy.policy_status == "ACTIVE",
                    )
                )
            }
            eligible_support = []
            for sp in support_policies:
                sr = sp.rules or {}
                det_code = sr.get("tagged_deterministic_policy_code")
                if det_code and det_code not in active_det_codes:
                    continue
                eligible_support.append(sp)
            if eligible_support:
                lines.append("")
                lines.append("ACTIVE SUPPORT POLICIES (AGENT INSTRUCTIONS):")
                for sp in eligible_support:
                    sr = sp.rules or {}
                    cat_scope = sr.get("applies_to_category", "REQUEST")
                    code_scope = sr.get("catalogue_code", "*")
                    det_code = sr.get("tagged_deterministic_policy_code", "—")
                    instr = sr.get("agent_instructions", "")
                    lines.append(
                        f"- [{cat_scope} / {code_scope} | Deterministic: {det_code}] "
                        f"{sp.policy_name}: {instr}"
                    )

        return "\n".join(lines)


def build_outbound_task_brief(task_id: str) -> str:
    with session_scope() as session:
        t = session.get(OutboundCampaignTask, task_id)
        if not t:
            return ""
        if t.campaign_type in ("OF_OFFER", "OF_TEST"):
            from agents.offer_sim import context_brief as of_brief, task_context as of_ctx

            ctx = of_ctx(task_id)
            return of_brief(ctx) if ctx else ""
        if t.campaign_type in ("CV_COLLECTIONS", "CV_TEST"):
            from agents.collections_sim import context_brief, task_context

            ctx = task_context(task_id)
            return context_brief(ctx) if ctx else ""
        head = (f"OUTBOUND TASK: {t.task_id}\n"
                f"Campaign Type: {t.campaign_type} (Policy: {t.policy_code})\n"
                f"Trigger: {t.trigger_reason}\n")
        if t.campaign_type == "SURPLUS_REFUND":
            return head + f"Surplus to refund: INR {t.amount_due_paise / 100:,.2f}"
        if t.campaign_type == "DISPUTE_FORM":
            from cms.models import Dispute, LedgerEntry

            d = session.get(Dispute, t.reference_id) if t.reference_id else None
            e = session.get(LedgerEntry, d.entry_id) if d and d.entry_id else None
            return head + (
                f"Dispute: {d.dispute_number if d else t.reference_id} | Amount: INR "
                f"{t.amount_due_paise / 100:,.2f}\n"
                + (f"Transaction: {e.merchant_name} on {e.value_date.isoformat()} for INR "
                   f"{e.transaction_amount_paise / 100:,.2f}\n" if e else "")
                + (f"Reason given when raised: {d.reason}" if d and d.reason else ""))
        if t.campaign_type == "FRAUD_ALERT":
            from cms.models import Authorisation

            a = session.get(Authorisation, t.reference_id) if t.reference_id else None
            when = a.authorised_at.strftime("%d %b %Y %H:%M") if a and a.authorised_at else "recently"
            return head + (
                f"Transaction to confirm: INR {t.amount_due_paise / 100:,.2f} at "
                f"{(a.merchant_name if a else None) or 'a merchant'} via "
                f"{a.transaction_channel if a else 'card'} on {when}")
        if t.campaign_type == "CARD_ACTIVATION":
            from cms.models import Card

            c = session.get(Card, t.reference_id) if t.reference_id else None
            return head + (f"Card to activate: {c.card_network} ending {c.card_last_four_digits} "
                           f"(status {c.card_status})" if c else "Card not found")
        if t.campaign_type == "OFFER_INTIMATION":
            from cms.models import Offer
            from cms.services.offers import OfferService

            o = session.get(Offer, t.reference_id) if t.reference_id else None
            if not o:
                return head + "Offer not found"
            svc = OfferService(session)
            terms = o.terms or {}
            return head + (
                f"Offer: {svc.headline(o)}\nStatus: {o.status} | Valid until "
                f"{o.valid_until.isoformat()}"
                + (f" | Rate {o.rate_pct_annual}% a year" if o.rate_pct_annual else "")
                + (f"\nTenure options: {terms['tenure_options']} months"
                   if terms.get("tenure_options") else ""))
        return head + (
            f"Bucket: {t.delinquency_bucket} | DPD: {t.dpd} | Amount Due: INR {t.amount_due_paise / 100:,.2f}\n"
            f"OTS Eligible: {t.ots_eligible}")


def make_dynamic_instruction(role_header: str):
    """Returns an ADK InstructionProvider callable that injects live program policies."""

    def _provider(ctx: Any) -> str:
        state = getattr(ctx, "state", {}) or {}
        policy_brief = state.get("program_policy_brief", "")
        task_brief = state.get("outbound_task_brief", "")
        account_id = state.get("account_id", "")
        is_live_voice = bool(state.get("is_live_voice"))
        parts = [role_header]
        if is_live_voice:
            parts.append(
                "\n--- VOICE & ACCENT ---\n"
                "Speak strictly in a natural, warm, professional Indian English accent "
                "(like an Indian banking support specialist from Bengaluru or Mumbai) — "
                "never use an American, British, or Australian accent. "
                "Pronounce Indian names and currency naturally in Indian English "
                "(e.g., 'rupees 12,450', 'lakhs', 'thousands'). "
                "If the customer speaks in Hindi or Hinglish, respond naturally in Hindi or Hinglish with an authentic Indian accent."
            )
        if account_id:
            parts.append(f"\nACTIVE ACCOUNT_ID: {account_id}")
        if policy_brief:
            parts.append(f"\n--- PROGRAM POLICIES ---\n{policy_brief}")
        if task_brief:
            parts.append(f"\n--- OUTBOUND CAMPAIGN CONTEXT ---\n{task_brief}")
        return "\n".join(parts)

    return _provider
