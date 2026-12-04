"""Recently viewed accounts.

Written whenever the console loads an account context; read back as the top twenty
for the operator. One row per (actor, account) so refresh does not duplicate.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.ids import new
from cms.models import Account, Customer, RecentAccountView

KEEP = 20


class RecentService:
    def __init__(self, session: Session):
        self.session = session

    def record(self, actor: str, account_id: str) -> None:
        if not account_id:
            return
        if not self.session.get(Account, account_id):
            return
        row = self.session.scalar(
            select(RecentAccountView).where(RecentAccountView.actor == actor,
                                            RecentAccountView.account_id == account_id))
        if row:
            row.viewed_at = datetime.now(timezone.utc)
        else:
            self.session.add(RecentAccountView(
                view_id=new("recent_view"), actor=actor, account_id=account_id,
                viewed_at=datetime.now(timezone.utc)))
        self.session.flush()
        self._trim(actor)

    def _trim(self, actor: str) -> None:
        rows = list(self.session.scalars(
            select(RecentAccountView).where(RecentAccountView.actor == actor)
            .order_by(RecentAccountView.viewed_at.desc())))
        for stale in rows[KEEP:]:
            self.session.delete(stale)
        self.session.flush()

    def list(self, actor: str, *, limit: int = KEEP) -> list[dict]:
        rows = list(self.session.scalars(
            select(RecentAccountView).where(RecentAccountView.actor == actor)
            .order_by(RecentAccountView.viewed_at.desc()).limit(limit)))
        account_ids = [row.account_id for row in rows]
        accounts = {a.account_id: a for a in self.session.scalars(
            select(Account).where(Account.account_id.in_(account_ids)))} if account_ids else {}
        customer_ids = {a.customer_id for a in accounts.values()}
        customers = {c.customer_id: c for c in self.session.scalars(
            select(Customer).where(Customer.customer_id.in_(customer_ids)))} if customer_ids else {}
        out = []
        for row in rows:
            account = accounts.get(row.account_id)
            if not account:
                continue
            customer = customers.get(account.customer_id)
            out.append({
                "account_id": account.account_id,
                "number": account.account_number,
                "customer_id": account.customer_id,
                "customer_name": (customer.customer_full_name if customer else None),
                "cif": customer.customer_cif if customer else None,
                "mobile": customer.customer_mobile_number if customer else None,
                "program_id": account.program_id,
                "status": account.account_status,
                "lifecycle": account.account_lifecycle,
                "viewed_at": row.viewed_at.isoformat(),
            })
        return out
