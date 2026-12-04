"""Display lookups for list pages: only the rows a page shows, never the whole book."""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.models import Account, Customer


def accounts_by_id(session: Session, account_ids: Iterable[str | None]) -> dict[str, Account]:
    ids = {a for a in account_ids if a}
    if not ids:
        return {}
    return {a.account_id: a for a in session.scalars(
        select(Account).where(Account.account_id.in_(ids)))}


def customers_by_id(session: Session, customer_ids: Iterable[str | None]) -> dict[str, Customer]:
    ids = {c for c in customer_ids if c}
    if not ids:
        return {}
    return {c.customer_id: c for c in session.scalars(
        select(Customer).where(Customer.customer_id.in_(ids)))}


def owners(session: Session, account_ids: Iterable[str | None]
           ) -> tuple[dict[str, Account], dict[str, Customer]]:
    accounts = accounts_by_id(session, account_ids)
    return accounts, customers_by_id(session, (a.customer_id for a in accounts.values()))


def account_numbers(session: Session, account_ids: Iterable[str | None]) -> dict[str, str]:
    return {k: a.account_number for k, a in accounts_by_id(session, account_ids).items()}
