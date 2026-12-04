"""Dynamic program-scoped instruction compiler for Google ADK agents.

Compiles live program policies from Unstop Core CMS (FEE, LOAN, BILL,
DELINQUENCY, SERVICE_REQUEST, CAMPAIGN) into structured instructions so
changing a policy in the Simulator immediately updates agent behavior.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from cms.core.db import session_scope
from cms.models import Account, Customer, OutboundCampaignTask, Program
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

        sr_policies = engine.with_category(acc.program_id, "SERVICE_REQUEST")
        for p in sr_policies:
            r = p.rules or {}
            sr_code = r.get("service_request_code")
            fee_code = r.get("attached_fee_policy_code")
            gating = r.get("gating_criteria") or {}
            header = f"- {p.policy_name} [{sr_code}" + (f" / Fee={fee_code}" if fee_code else "") + "]"
            lines.append(header)
            lines.append(
                f"  Gating: no_delinquency={gating.get('disallow_current_delinquency')}, "
                f"min_cycle_txns={gating.get('min_cycle_txn_count', 0)}, "
                f"min_cycle_spend_inr={(gating.get('min_cycle_txn_value_paise') or 0) / 100:.0f}, "
                f"max_historic_dpd={gating.get('max_historic_dpd')}, "
                f"no_restrictive_block={gating.get('disallow_restrictive_block_code')}"
            )
            if r.get("is_numeric") and r.get("slabs"):
                slab_parts = []
                for sl in r["slabs"]:
                    lo = (sl.get("min_amount_paise") or 0) / 100
                    hi = f"INR {sl['max_amount_paise'] / 100:,.0f}" if sl.get("max_amount_paise") else "Unbounded"
                    act = sl.get("action")
                    team = f" ({sl['approval_team']})" if sl.get("approval_team") else ""
                    slab_parts.append(f"INR {lo:,.0f}..{hi} -> {act}{team}")
                lines.append("  Slabs: " + " | ".join(slab_parts))
            else:
                lines.append(
                    f"  Action: {r.get('default_action')} "
                    + (f"(Team: {r.get('default_approval_team')})" if r.get("default_approval_team") else "(STP)")
                )

        camp_policies = engine.with_category(acc.program_id, "CAMPAIGN")
        if camp_policies:
            lines.append("")
            lines.append("ACTIVE OUTBOUND CAMPAIGN POLICIES:")
            for cp in camp_policies:
                lines.append(f"- {cp.policy_code}: {cp.rules}")

        return "\n".join(lines)


def build_outbound_task_brief(task_id: str) -> str:
    with session_scope() as session:
        t = session.get(OutboundCampaignTask, task_id)
        if not t:
            return ""
        return (
            f"OUTBOUND TASK: {t.task_id}\n"
            f"Campaign Type: {t.campaign_type} (Policy: {t.policy_code})\n"
            f"Trigger: {t.trigger_reason}\n"
            f"Bucket: {t.delinquency_bucket} | DPD: {t.dpd} | Amount Due: INR {t.amount_due_paise / 100:,.2f}\n"
            f"OTS Eligible: {t.ots_eligible}"
        )


def make_dynamic_instruction(role_header: str):
    """Returns an ADK InstructionProvider callable that injects live program policies."""

    def _provider(ctx: Any) -> str:
        state = getattr(ctx, "state", {}) or {}
        policy_brief = state.get("program_policy_brief", "")
        task_brief = state.get("outbound_task_brief", "")
        account_id = state.get("account_id", "")
        parts = [role_header]
        if account_id:
            parts.append(f"\nACTIVE ACCOUNT_ID: {account_id}")
        if policy_brief:
            parts.append(f"\n--- PROGRAM POLICIES ---\n{policy_brief}")
        if task_brief:
            parts.append(f"\n--- OUTBOUND CAMPAIGN CONTEXT ---\n{task_brief}")
        return "\n".join(parts)

    return _provider
