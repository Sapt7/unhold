"""Audit trail.

Every mutation is an ``Operation`` row: who (actor), what (type and the request
payload), on which account, when, and what actually happened (result). This
module only reads and groups them - it never writes.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.models import Account, Customer, Operation

#: Operation type prefix/name -> audit group shown in the console.
GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Access", ("ROLE_", "TEAM_", "USER_", "ACCESS_")),
    ("Money", ("REPAYMENT", "SETTLEMENT", "DIRECT_SETTLEMENT", "REFUND", "FEE", "WAIVER",
               "SURPLUS", "ALLOCATION", "REWARD", "AUTHORISATION", "REVERSAL")),
    ("Collections", ("COLLECTION", "PTP", "OTS", "ACCOUNT_WRITE_OFF")),
    ("Requests", ("SR_", "QUERY")),
    ("Cards & blocks", ("CARD_", "ACCOUNT_BLOCK", "BLOCK")),
    ("Configuration", ("POLICY", "PROGRAM")),
    ("Loans", ("LOAN", "EMI", "FORECLOSURE", "QUOTE")),
    ("Disputes", ("DISPUTE", "CHARGEBACK")),
    ("Communications", ("STATEMENT_EMAIL",)),
)


def group_for(operation_type: str) -> str:
    t = (operation_type or "").upper()
    for label, prefixes in GROUPS:
        if any(t.startswith(p) or p in t for p in prefixes):
            return label
    return "Other"


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class AuditService:
    def __init__(self, session: Session):
        self.session = session

    def _numbers(self) -> tuple[dict[str, Any], dict[str, str]]:
        accounts = list(self.session.scalars(select(Account)))
        customers = {c.customer_id: c.customer_full_name for c in self.session.scalars(select(Customer))}
        return ({a.account_id: a.account_number for a in accounts},
                {a.account_id: customers.get(a.customer_id, "") for a in accounts})

    def to_dict(self, op: Operation, numbers: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
        return {"operation_id": op.operation_id, "operation_type": op.operation_type,
                "group": group_for(op.operation_type), "status": op.status,
                "actor": op.actor, "account_id": op.account_id,
                "account_number": numbers.get(op.account_id),
                "customer_name": names.get(op.account_id),
                "idempotency_key": op.idempotency_key,
                "payload": op.payload, "result": op.result,
                "created_at": _utc(op.created_at).isoformat()}

    def events(self, *, actor: str | None = None, operation_type: str | None = None,
               group: str | None = None, account_id: str | None = None,
               date_from: date | None = None, date_to: date | None = None,
               q: str | None = None, limit: int = 300) -> list[dict[str, Any]]:
        stmt = select(Operation)
        if actor:
            stmt = stmt.where(Operation.actor == actor)
        if operation_type:
            stmt = stmt.where(Operation.operation_type == operation_type)
        if account_id:
            stmt = stmt.where(Operation.account_id == account_id)
        if date_from:
            stmt = stmt.where(Operation.created_at >= datetime.combine(
                date_from, datetime.min.time(), tzinfo=timezone.utc))
        if date_to:
            stmt = stmt.where(Operation.created_at < datetime.combine(
                date_to + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
        rows = list(self.session.scalars(
            stmt.order_by(Operation.created_at.desc()).limit(max(limit * 3, limit))))
        numbers, names = self._numbers()
        items = [self.to_dict(r, numbers, names) for r in rows]
        if group:
            items = [i for i in items if i["group"] == group]
        if q:
            tokens = q.lower().split()
            def hay(i: dict) -> str:
                return " ".join(str(x) for x in (
                    i["operation_id"], i["operation_type"], i["actor"],
                    i["account_number"], i["customer_name"], i["payload"],
                    i["result"])).lower()
            items = [i for i in items if all(t in hay(i) for t in tokens)]
        return items[:limit]

    def summary(self, *, days: int = 14) -> dict[str, Any]:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        rows = list(self.session.scalars(select(Operation).where(Operation.created_at >= since)))
        by_day: Counter[str] = Counter()
        for r in rows:
            by_day[_utc(r.created_at).date().isoformat()] += 1
        today = datetime.now(timezone.utc).date()
        series = [{"date": (today - timedelta(days=i)).isoformat(),
                   "count": by_day.get((today - timedelta(days=i)).isoformat(), 0)}
                  for i in range(days - 1, -1, -1)]
        all_rows = list(self.session.scalars(select(Operation)))
        return {
            "total": len(all_rows),
            "last_24h": sum(1 for r in all_rows
                            if _utc(r.created_at) >= datetime.now(timezone.utc) - timedelta(hours=24)),
            "by_group": dict(Counter(group_for(r.operation_type) for r in all_rows)),
            "by_actor": dict(Counter(r.actor or "—" for r in all_rows).most_common(12)),
            "types": sorted({r.operation_type for r in all_rows}),
            "actors": sorted({r.actor for r in all_rows if r.actor}),
            "series": series,
        }
