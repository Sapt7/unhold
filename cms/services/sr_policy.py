"""Permissible Service Request Policy evaluation framework.

Evaluates program-scoped permissible policies for service requests such as:
- FEE_WAIVER (attached to each individual fee/charge policy)
- INTEREST_WAIVER (EMI interest waiver)
- LIMIT_INCREASE (Credit limit increase)
- SUPPLEMENTARY_CARD (Supplementary card)
- ADDON_CARD (Add-on card)
- ONE_TIME_SETTLEMENT (One-time settlement)

Each policy defines:
1. Gating criteria (current delinquency, min transactions per billing cycle,
   min spend value per billing cycle, max historic DPD, restrictive block codes).
2. Resolution routing: for numeric policies, configurable slabs that either
   AUTO_RESOLVE (STP) or REQUIRE_APPROVAL with a specific team (NSTP), or DENY.
   For non-numeric policies, a default_action + default_approval_team.

Voice agents look up this evaluation before attempting to log a request.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cms.core import clock
from cms.core.config import settings
from cms.core.errors import NotFound
from cms.domain.enums import PolicyCategory
from cms.models import (Account, BlockCode, BucketBalance, BucketBalanceAudit,
                        Delinquency, FeeCharge, LedgerEntry, Policy)
from cms.services.blockcodes import BlockCodeService
from cms.services.policy import PolicyEngine


def _inr(paise: int, currency: str | None = None) -> str:
    ccy = currency or settings.default_currency
    return f"{ccy} {paise / 100:,.2f}"


class ServiceRequestPolicyService:
    def __init__(self, session: Session):
        self.session = session
        self.policies = PolicyEngine(session)
        self.block_codes = BlockCodeService(session)

    # -- live account facts ------------------------------------------------
    def _cycle_window_start(self, program_id: str, as_of: date) -> date:
        cal = self.policies.optional(
            program_id, "BILLING_CYCLE", category=PolicyCategory.BILLING_CYCLE.value
        )
        if cal and isinstance(cal.rules, dict):
            raw_dates = cal.rules.get("cycle_dates") or []
            past = []
            for d in raw_dates:
                try:
                    dt = date.fromisoformat(str(d))
                    if dt <= as_of:
                        past.append(dt)
                except ValueError:
                    continue
            if past:
                # Use the most recent cycle boundary, ensuring at least a 30-day
                # lookback if today happens to be right on the cycle boundary.
                latest = max(past)
                if (as_of - latest).days < 1 and len(past) >= 2:
                    return sorted(past)[-2]
                return latest
        return as_of - timedelta(days=30)

    def account_facts(self, account: Account, *, as_of: date | None = None) -> dict[str, Any]:
        today = as_of or clock.today()
        delinq = self.session.scalar(
            select(Delinquency).where(Delinquency.account_id == account.account_id)
        )
        current_dpd = int(delinq.dpd) if delinq else 0
        delinq_status = delinq.delinquency_status if delinq else "CURRENT"
        is_currently_delinquent = (
            current_dpd > 0
            or account.account_lifecycle in ("DELINQUENT", "NPA", "CHARGE_OFF", "WRITE_OFF")
            or delinq_status not in ("CURRENT", None, "")
        )

        # Historic max DPD across current delinquency, bucket balances, and audit log
        max_audit_dpd = self.session.scalar(
            select(func.coalesce(func.max(BucketBalanceAudit.dpd), 0)).where(
                BucketBalanceAudit.account_id == account.account_id
            )
        ) or 0
        max_bucket_dpd = self.session.scalar(
            select(func.coalesce(func.max(BucketBalance.max_dpd), 0)).where(
                BucketBalance.account_id == account.account_id
            )
        ) or 0
        max_historic_dpd = max(current_dpd, int(max_audit_dpd), int(max_bucket_dpd))

        # Billing-cycle spend transactions (count & value)
        cycle_start = self._cycle_window_start(account.program_id, today)
        spend_rows = list(
            self.session.scalars(
                select(LedgerEntry).where(
                    LedgerEntry.account_id == account.account_id,
                    LedgerEntry.ledger_code.in_(["PRINCIPAL", "CASH_PRINCIPAL"]),
                    LedgerEntry.entry_direction == "D",
                    LedgerEntry.reversal_of.is_(None),
                    LedgerEntry.transaction_date >= cycle_start,
                    LedgerEntry.transaction_date <= today,
                )
            )
        )
        cycle_txn_count = len(spend_rows)
        cycle_txn_value_paise = sum(int(r.transaction_amount_paise or 0) for r in spend_rows)

        # Active block codes & restrictiveness
        eff = self.block_codes.effective(account.account_id)
        applied_rows = eff.get("applied") or []
        active_aliases = [a["alias"] for a in applied_rows if a.get("alias")]
        restrictive_aliases: list[str] = []
        if active_aliases:
            defs = {
                bc.block_code_alias_name: bc
                for bc in self.session.scalars(
                    select(BlockCode).where(
                        BlockCode.program_id == account.program_id,
                        BlockCode.block_code_alias_name.in_(active_aliases),
                    )
                )
            }
            for alias in active_aliases:
                bc = defs.get(alias)
                matrix = (bc.block_code_function_matrix or {}) if bc else {}
                if any(not bool(v) for v in matrix.values()):
                    restrictive_aliases.append(alias)

        return {
            "account_id": account.account_id,
            "program_id": account.program_id,
            "account_status": account.account_status,
            "account_lifecycle": account.account_lifecycle,
            "current_dpd": current_dpd,
            "delinquency_status": delinq_status,
            "is_currently_delinquent": is_currently_delinquent,
            "max_historic_dpd": max_historic_dpd,
            "cycle_window_start": cycle_start.isoformat(),
            "cycle_txn_count": cycle_txn_count,
            "cycle_txn_value_paise": cycle_txn_value_paise,
            "active_block_codes": active_aliases,
            "active_restrictive_block_codes": restrictive_aliases,
            "has_restrictive_block_code": len(restrictive_aliases) > 0,
            "restricted_actions": eff.get("restricted_actions") or [],
        }

    # -- policy resolution & evaluation ------------------------------------
    def list_for_program(self, program_id: str) -> list[Policy]:
        return self.policies.with_category(program_id, PolicyCategory.SERVICE_REQUEST.value)

    def resolve_policy(
        self,
        account: Account,
        service_request_code: str,
        *,
        fee_policy_code: str | None = None,
        fee_charge_id: str | None = None,
    ) -> tuple[Policy | None, str | None]:
        sr_code = service_request_code.upper()
        resolved_fee_code = fee_policy_code.upper() if fee_policy_code else None
        if sr_code == "FEE_WAIVER" and not resolved_fee_code and fee_charge_id:
            fc = self.session.get(FeeCharge, fee_charge_id)
            if fc and fc.account_id == account.account_id:
                resolved_fee_code = fc.policy_code
        policy = self.policies.service_request_policy(
            account.program_id, sr_code, fee_policy_code=resolved_fee_code
        )
        return policy, resolved_fee_code

    def evaluate(
        self,
        account_id: str,
        service_request_code: str,
        *,
        fee_policy_code: str | None = None,
        fee_charge_id: str | None = None,
        requested_amount_paise: int | None = None,
    ) -> dict[str, Any]:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})

        sr_code = service_request_code.upper()
        facts = self.account_facts(account)
        policy, resolved_fee_code = self.resolve_policy(
            account,
            sr_code,
            fee_policy_code=fee_policy_code,
            fee_charge_id=fee_charge_id,
        )

        if not policy:
            detail = (
                f"No permissible policy configured for {sr_code}"
                + (f" attached to fee policy {resolved_fee_code}" if resolved_fee_code else "")
                + " on this program."
            )
            return {
                "permitted": False,
                "decision": "DENIED",
                "reason_code": "POLICY_NOT_CONFIGURED",
                "workflow_type": None,
                "approval_team": None,
                "matched_slab": None,
                "service_request_code": sr_code,
                "attached_fee_policy_code": resolved_fee_code,
                "policy": None,
                "facts": facts,
                "gating_checks": [],
                "failures": [detail],
                "summary": detail,
            }

        rules = policy.rules or {}
        gating = rules.get("gating_criteria") or {}
        checks: list[dict[str, Any]] = []
        failures: list[str] = []

        # 1. Current delinquency gate
        if gating.get("disallow_current_delinquency"):
            passed = not facts["is_currently_delinquent"]
            reason = (
                "Account is current (0 DPD)"
                if passed
                else f"Account is currently delinquent (DPD {facts['current_dpd']}, lifecycle {facts['account_lifecycle']})"
            )
            checks.append({
                "criterion": "disallow_current_delinquency",
                "label": "No Current Delinquency",
                "required": "Account must not be currently delinquent",
                "actual": f"DPD {facts['current_dpd']} ({facts['delinquency_status']})",
                "passed": passed,
                "reason": reason,
            })
            if not passed:
                failures.append(reason)

        # 2. Minimum transactions per billing cycle
        min_cnt = gating.get("min_cycle_txn_count")
        if min_cnt is not None and int(min_cnt) > 0:
            req_cnt = int(min_cnt)
            act_cnt = int(facts["cycle_txn_count"])
            passed = act_cnt >= req_cnt
            reason = (
                f"{act_cnt} cycle transactions meets minimum {req_cnt}"
                if passed
                else f"Only {act_cnt} transactions in current billing cycle; requires at least {req_cnt}"
            )
            checks.append({
                "criterion": "min_cycle_txn_count",
                "label": "Minimum Cycle Transaction Count",
                "required": f">= {req_cnt} transactions / cycle",
                "actual": f"{act_cnt} transactions",
                "passed": passed,
                "reason": reason,
            })
            if not passed:
                failures.append(reason)

        # 3. Minimum spend value per billing cycle
        min_val = gating.get("min_cycle_txn_value_paise")
        if min_val is not None and int(min_val) > 0:
            req_val = int(min_val)
            act_val = int(facts["cycle_txn_value_paise"])
            passed = act_val >= req_val
            reason = (
                f"Cycle spend {_inr(act_val)} meets minimum {_inr(req_val)}"
                if passed
                else f"Cycle spend {_inr(act_val)} is below required minimum {_inr(req_val)}"
            )
            checks.append({
                "criterion": "min_cycle_txn_value_paise",
                "label": "Minimum Cycle Spend Value",
                "required": f">= {_inr(req_val)} / cycle",
                "actual": _inr(act_val),
                "passed": passed,
                "reason": reason,
            })
            if not passed:
                failures.append(reason)

        # 4. Maximum historic DPD
        max_dpd = gating.get("max_historic_dpd")
        if max_dpd is not None:
            req_dpd = int(max_dpd)
            act_dpd = int(facts["max_historic_dpd"])
            passed = act_dpd <= req_dpd
            reason = (
                f"Historic max DPD {act_dpd} is within allowed <= {req_dpd} days"
                if passed
                else f"Historic max DPD {act_dpd} exceeds allowed threshold of {req_dpd} days"
            )
            checks.append({
                "criterion": "max_historic_dpd",
                "label": "Maximum Historic DPD",
                "required": f"<= {req_dpd} DPD",
                "actual": f"{act_dpd} DPD",
                "passed": passed,
                "reason": reason,
            })
            if not passed:
                failures.append(reason)

        # 5. Restrictive block code gate
        if gating.get("disallow_restrictive_block_code"):
            allowed = {str(x).upper() for x in (gating.get("allowed_block_codes") or [])}
            blocking = [
                c for c in facts["active_restrictive_block_codes"]
                if c.upper() not in allowed
            ]
            passed = len(blocking) == 0
            reason = (
                "No restrictive block codes active"
                if passed
                else f"Restrictive block code(s) active: {', '.join(blocking)}"
            )
            checks.append({
                "criterion": "disallow_restrictive_block_code",
                "label": "No Restrictive Block Code",
                "required": "No active restrictive block code",
                "actual": ", ".join(blocking) if blocking else "None",
                "passed": passed,
                "reason": reason,
            })
            if not passed:
                failures.append(reason)

        policy_meta = {
            "policy_id": policy.policy_id,
            "policy_code": policy.policy_code,
            "policy_name": policy.policy_name,
            "version": policy.policy_version,
            "service_request_code": rules.get("service_request_code"),
            "attached_fee_policy_code": rules.get("attached_fee_policy_code"),
            "is_numeric": bool(rules.get("is_numeric", False)),
            "numeric_metric": rules.get("numeric_metric"),
        }

        if failures:
            return {
                "permitted": False,
                "decision": "DENIED",
                "reason_code": "GATING_CRITERIA_FAILED",
                "workflow_type": None,
                "approval_team": None,
                "matched_slab": None,
                "service_request_code": sr_code,
                "attached_fee_policy_code": resolved_fee_code,
                "policy": policy_meta,
                "facts": facts,
                "gating_checks": checks,
                "failures": failures,
                "summary": f"Not permissible under {policy.policy_name}: " + "; ".join(failures),
            }

        # Gating passed -> evaluate numeric slabs or default non-numeric action
        if bool(rules.get("is_numeric", False)):
            if requested_amount_paise is None or int(requested_amount_paise) <= 0:
                msg = "A positive numeric amount is required to evaluate slabs for this policy."
                return {
                    "permitted": False,
                    "decision": "DENIED",
                    "reason_code": "AMOUNT_REQUIRED",
                    "workflow_type": None,
                    "approval_team": None,
                    "matched_slab": None,
                    "service_request_code": sr_code,
                    "attached_fee_policy_code": resolved_fee_code,
                    "policy": policy_meta,
                    "facts": facts,
                    "gating_checks": checks,
                    "failures": [msg],
                    "summary": msg,
                }

            amt = int(requested_amount_paise)
            matched: dict[str, Any] | None = None
            for slab in rules.get("slabs") or []:
                lo = int(slab.get("min_amount_paise") or 0)
                hi = slab.get("max_amount_paise")
                if amt >= lo and (hi is None or amt <= int(hi)):
                    matched = slab
                    break

            if not matched:
                msg = f"Requested amount {_inr(amt)} falls outside all configured slabs."
                return {
                    "permitted": False,
                    "decision": "DENIED",
                    "reason_code": "OUTSIDE_SLABS",
                    "workflow_type": None,
                    "approval_team": None,
                    "matched_slab": None,
                    "service_request_code": sr_code,
                    "attached_fee_policy_code": resolved_fee_code,
                    "policy": policy_meta,
                    "facts": facts,
                    "gating_checks": checks,
                    "failures": [msg],
                    "summary": msg,
                }

            action = str(matched.get("action") or "DENY").upper()
            if action == "DENY":
                msg = f"Requested amount {_inr(amt)} is denied by policy slab ({matched.get('label') or 'denied slab'})."
                return {
                    "permitted": False,
                    "decision": "DENIED",
                    "reason_code": "SLAB_DENIED",
                    "workflow_type": None,
                    "approval_team": None,
                    "matched_slab": matched,
                    "service_request_code": sr_code,
                    "attached_fee_policy_code": resolved_fee_code,
                    "policy": policy_meta,
                    "facts": facts,
                    "gating_checks": checks,
                    "failures": [msg],
                    "summary": msg,
                }
            if action == "AUTO_RESOLVE":
                return {
                    "permitted": True,
                    "decision": "AUTO_RESOLVE",
                    "reason_code": "SLAB_AUTO_RESOLVE",
                    "workflow_type": "STP",
                    "approval_team": None,
                    "matched_slab": matched,
                    "service_request_code": sr_code,
                    "attached_fee_policy_code": resolved_fee_code,
                    "policy": policy_meta,
                    "facts": facts,
                    "gating_checks": checks,
                    "failures": [],
                    "summary": f"Permissible for automatic resolution (STP) under slab: {matched.get('label') or _inr(amt)}.",
                }
            team = matched.get("approval_team")
            return {
                "permitted": True,
                "decision": "REQUIRE_APPROVAL",
                "reason_code": "SLAB_REQUIRES_APPROVAL",
                "workflow_type": "NSTP",
                "approval_team": team,
                "matched_slab": matched,
                "service_request_code": sr_code,
                "attached_fee_policy_code": resolved_fee_code,
                "policy": policy_meta,
                "facts": facts,
                "gating_checks": checks,
                "failures": [],
                "summary": f"Permissible with approval from team {team} under slab: {matched.get('label') or _inr(amt)}.",
            }

        # Non-numeric policy
        default_action = str(rules.get("default_action") or "REQUIRE_APPROVAL").upper()
        if default_action == "AUTO_RESOLVE":
            return {
                "permitted": True,
                "decision": "AUTO_RESOLVE",
                "reason_code": "POLICY_AUTO_RESOLVE",
                "workflow_type": "STP",
                "approval_team": None,
                "matched_slab": None,
                "service_request_code": sr_code,
                "attached_fee_policy_code": resolved_fee_code,
                "policy": policy_meta,
                "facts": facts,
                "gating_checks": checks,
                "failures": [],
                "summary": f"Permissible for automatic resolution (STP) under {policy.policy_name}.",
            }
        if default_action == "DENY":
            msg = f"Denied by {policy.policy_name}."
            return {
                "permitted": False,
                "decision": "DENIED",
                "reason_code": "POLICY_DENIED",
                "workflow_type": None,
                "approval_team": None,
                "matched_slab": None,
                "service_request_code": sr_code,
                "attached_fee_policy_code": resolved_fee_code,
                "policy": policy_meta,
                "facts": facts,
                "gating_checks": checks,
                "failures": [msg],
                "summary": msg,
            }
        team = rules.get("default_approval_team")
        return {
            "permitted": True,
            "decision": "REQUIRE_APPROVAL",
            "reason_code": "POLICY_REQUIRES_APPROVAL",
            "workflow_type": "NSTP",
            "approval_team": team,
            "matched_slab": None,
            "service_request_code": sr_code,
            "attached_fee_policy_code": resolved_fee_code,
            "policy": policy_meta,
            "facts": facts,
            "gating_checks": checks,
            "failures": [],
            "summary": f"Permissible with approval from team {team} under {policy.policy_name}.",
        }
