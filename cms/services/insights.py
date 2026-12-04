"""Read-only aggregates: the operator's home page and per-program metrics."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core import clock
from cms.domain.enums import LedgerEvent
from cms.models import (Account, AccountLimits, CommunicationLog, DayRun, Delinquency,
                        Dispute, FeeCharge, LedgerVoucher, Operation, Program,
                        ServiceRequest)
from cms.services.sr_workflow import TERMINAL, sla_state


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _series(values: dict[str, int], days: int) -> list[dict[str, Any]]:
    today = datetime.now(timezone.utc).date()
    return [{"date": (today - timedelta(days=i)).isoformat(),
             "value": values.get((today - timedelta(days=i)).isoformat(), 0)}
            for i in range(days - 1, -1, -1)]


class InsightService:
    def __init__(self, session: Session):
        self.session = session

    # ---- home ------------------------------------------------------------------
    def home(self, actor: str, *, days: int = 14) -> dict[str, Any]:
        from cms.services.audit import AuditService
        from cms.services.collections import CollectionsService

        requests = list(self.session.scalars(select(ServiceRequest)))
        open_reqs = [r for r in requests if r.service_request_status not in TERMINAL]
        states = {r.service_request_id: sla_state(r)["sla_state"] for r in open_reqs}
        approvals = [r for r in open_reqs if r.service_request_status == "PENDING_APPROVAL"
                     and r.created_by != actor]
        mine = [r for r in open_reqs if r.assigned_to == actor]

        disputes = list(self.session.scalars(
            select(Dispute).where(Dispute.dispute_status == "OPEN")))
        latest_run = self.session.scalar(
            select(DayRun).where(DayRun.simulation_id == "")
            .order_by(DayRun.business_date.desc()))
        since = datetime.now(timezone.utc) - timedelta(days=7)
        comms = [c for c in self.session.scalars(select(CommunicationLog))
                 if _utc(c.created_at) >= since]

        sr_by_day: Counter[str] = Counter(_utc(r.created_at).date().isoformat() for r in requests)
        pay_by_day: Counter[str] = Counter()
        for v in self.session.scalars(select(LedgerVoucher).where(
                LedgerVoucher.event_type == LedgerEvent.REPAYMENT_RECEIPT.value)):
            pay_by_day[_utc(v.posted_at).date().isoformat()] += v.total_credit_paise
        ops_by_day: Counter[str] = Counter(
            _utc(o.created_at).date().isoformat()
            for o in self.session.scalars(select(Operation)))

        def brief(r: ServiceRequest) -> dict[str, Any]:
            return {"service_request_id": r.service_request_id, "number": r.request_number,
                    "type": r.service_request_type, "status": r.service_request_status,
                    "priority": r.priority, "account_id": r.account_id,
                    "created_by": r.created_by, "assigned_to": r.assigned_to,
                    "sla_due_at": _utc(r.sla_due_at).isoformat() if r.sla_due_at else None,
                    **sla_state(r)}

        urgent = sorted(
            [r for r in open_reqs if states[r.service_request_id] in ("BREACHED", "AT_RISK")],
            key=lambda r: _utc(r.sla_due_at) or datetime.max.replace(tzinfo=timezone.utc))
        return {
            "actor": actor,
            "business_date": clock.today().isoformat(),
            "requests": {
                "open": len(open_reqs),
                "approvals_waiting": len(approvals),
                "assigned_to_me": len(mine),
                "sla_breached": sum(1 for v in states.values() if v == "BREACHED"),
                "sla_at_risk": sum(1 for v in states.values() if v == "AT_RISK"),
                "urgent": [brief(r) for r in urgent[:6]],
                "approvals": [brief(r) for r in approvals[:6]],
                "mine": [brief(r) for r in mine[:6]],
            },
            "collections": CollectionsService(self.session).counts_for(actor),
            "disputes": {"open": len(disputes),
                         "amount_paise": sum(d.amount_paise for d in disputes)},
            "batch": ({"business_date": latest_run.business_date.isoformat(),
                       "day_type": latest_run.day_type,
                       "status": latest_run.day_run_status,
                       "eod_completed_at": _utc(latest_run.eod_completed_at).isoformat()
                       if latest_run.eod_completed_at else None,
                       "sod_completed_at": _utc(latest_run.sod_completed_at).isoformat()
                       if latest_run.sod_completed_at else None} if latest_run else None),
            "communications": {"statements_emailed_7d": len(comms),
                               "bounced_7d": sum(1 for c in comms if c.delivery_status == "BOUNCED")},
            "activity": AuditService(self.session).events(actor=actor, limit=8),
            "trends": {"requests": _series(dict(sr_by_day), days),
                       "repayments_paise": _series(dict(pay_by_day), days),
                       "operations": _series(dict(ops_by_day), days)},
        }

    # ---- programs ----------------------------------------------------------------
    def program_metrics(self, program_id: str | None = None) -> list[dict[str, Any]]:
        from cms.services.ledger import LedgerService

        ledger = LedgerService(self.session)
        programs = list(self.session.scalars(
            select(Program).where(Program.program_id == program_id) if program_id
            else select(Program)))
        out = []
        for p in programs:
            accounts = list(self.session.scalars(
                select(Account).where(Account.program_id == p.program_id)))
            ids = [a.account_id for a in accounts]
            limits = {l.account_id: l for l in self.session.scalars(
                select(AccountLimits).where(AccountLimits.account_id.in_(ids)))} if ids else {}
            delinq = {d.account_id: d for d in self.session.scalars(
                select(Delinquency).where(Delinquency.account_id.in_(ids)))} if ids else {}
            fees = list(self.session.scalars(
                select(FeeCharge).where(FeeCharge.account_id.in_(ids)))) if ids else []
            book = 0
            for a in accounts:
                book += ledger.balance(a.account_id).total_outstanding_paise
            total_limit = sum(l.account_allocated_limit for l in limits.values())
            used = sum(l.account_used_limit for l in limits.values())
            mix: dict[str, dict[str, int]] = defaultdict(lambda: {"accounts": 0, "overdue_paise": 0})
            for a in accounts:
                d = delinq.get(a.account_id)
                bucket = d.bucket if d and (d.dpd > 0 or d.overdue_amount_paise > 0) else "CURRENT"
                mix[bucket]["accounts"] += 1
                mix[bucket]["overdue_paise"] += d.overdue_amount_paise if d else 0
            fee_income = sum(f.fee_amount_paise for f in fees if f.fee_class == "FEE")
            charge_income = sum(f.fee_amount_paise for f in fees if f.fee_class != "FEE")
            waived = sum(int(f.waived_amount_paise or 0) for f in fees)
            open_srs = len([r for r in self.session.scalars(
                select(ServiceRequest).where(ServiceRequest.account_id.in_(ids)))
                if r.service_request_status not in TERMINAL]) if ids else 0
            delinquent = sum(v["accounts"] for k, v in mix.items() if k != "CURRENT")
            out.append({
                "program_id": p.program_id, "program_number": p.program_number,
                "program_name": p.program_name, "program_code": p.programme_code,
                "accounts": len(accounts),
                "active_accounts": sum(1 for a in accounts if a.account_status == "ACTIVE"),
                "book_paise": book,
                "total_limit_paise": total_limit,
                "used_limit_paise": used,
                "utilisation_bp": int(used * 10_000 / total_limit) if total_limit else 0,
                "delinquent_accounts": delinquent,
                "delinquency_rate_bp": int(delinquent * 10_000 / len(accounts)) if accounts else 0,
                "delinquency_mix": dict(mix),
                "fee_income_paise": fee_income,
                "charge_income_paise": charge_income,
                "waived_paise": waived,
                "net_fee_income_paise": fee_income + charge_income - waived,
                "open_service_requests": open_srs,
            })
        return out
