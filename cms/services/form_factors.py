"""Form factors: the cards and UPI handles an account transacts with.

One account can hold several cards (physical, virtual, replacement) and several
UPI handles, each with its own status. This service is the read model for the
Account 360 form-factor tab and the issue/block operations behind it.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import Conflict, NotFound
from cms.core.ids import new
from cms.models import Account, Card, Customer, UpiHandle


def _slug(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum() or ch == ".")[:24] or "customer"


class FormFactorService:
    def __init__(self, session: Session):
        self.session = session

    def snapshot(self, account_id: str) -> dict:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        cards = list(self.session.scalars(
            select(Card).where(Card.account_id == account_id)
            .order_by(Card.created_at)))
        handles = list(self.session.scalars(
            select(UpiHandle).where(UpiHandle.account_id == account_id)
            .order_by(UpiHandle.created_at)))
        return {"account_id": account_id,
                "cards": [
                    {"card_id": c.card_id, "network": c.card_network,
                     "category": c.card_category, "status": c.card_status,
                     "last_four": c.card_last_four_digits,
                     "expiry": c.card_expiry_date.isoformat(),
                     "customer_name": c.card_customer_name,
                     "upi_enabled": c.upi_enabled,
                     "controls": {"atm": c.domestic_atm, "pos": c.domestic_pos,
                                  "online": c.domestic_ecom,
                                  "contactless": c.domestic_contactless,
                                  "international": c.international_ecom}}
                    for c in cards],
                "upi_handles": [
                    {"upi_handle_id": h.upi_handle_id, "vpa": h.vpa,
                     "status": h.handle_status, "card_id": h.card_id,
                     "device_ref": h.device_ref,
                     "created_at": h.created_at.isoformat()}
                    for h in handles],
                "counts": {"cards": len(cards), "upi_handles": len(handles)}}

    def issue_upi(self, account_id: str, *, vpa: str | None = None,
                  card_id: str | None = None, device_ref: str | None = None
                  ) -> UpiHandle:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        if card_id:
            card = self.session.get(Card, card_id)
            if not card or card.account_id != account_id:
                raise NotFound("card not found on this account",
                               details={"card_id": card_id})

        if vpa is None:
            customer = self.session.get(Customer, account.customer_id)
            vpa = f"{_slug(customer.customer_full_name)}{len(self.list(account_id)) + 1}@sunrise"
        existing = self.session.scalar(select(UpiHandle).where(UpiHandle.vpa == vpa))
        if existing:
            raise Conflict("that VPA is already taken", code="DUPLICATE_VPA",
                           details={"vpa": vpa})

        handle = UpiHandle(upi_handle_id=new("upi_handle"), account_id=account_id,
                           card_id=card_id, vpa=vpa, handle_status="ACTIVE",
                           device_ref=device_ref)
        self.session.add(handle)
        self.session.flush()
        return handle

    def list(self, account_id: str) -> list[UpiHandle]:
        return list(self.session.scalars(
            select(UpiHandle).where(UpiHandle.account_id == account_id)))

    def set_status(self, upi_handle_id: str, status: str) -> UpiHandle:
        if status not in ("ACTIVE", "BLOCKED", "REMOVED"):
            raise Conflict("unknown handle status", code="BAD_HANDLE_STATUS",
                           details={"supported": ["ACTIVE", "BLOCKED", "REMOVED"]})
        handle = self.session.get(UpiHandle, upi_handle_id)
        if not handle:
            raise NotFound("UPI handle not found",
                           details={"upi_handle_id": upi_handle_id})
        handle.handle_status = status
        self.session.flush()
        return handle
