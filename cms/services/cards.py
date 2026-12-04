"""Card lifecycle, controls and replacement."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core import clock
from cms.core.errors import Conflict, NotFound
from cms.core.ids import new
from cms.models import Account, Card, Customer
from cms.services.blockcodes import BlockCodeService


class CardService:
    def __init__(self, session: Session):
        self.session = session
        self.block_codes = BlockCodeService(session)

    def get(self, card_id: str) -> Card:
        card = self.session.get(Card, card_id)
        if not card:
            raise NotFound("card not found", details={"card_id": card_id})
        return card

    def list_for_account(self, account_id: str) -> list[Card]:
        return list(self.session.scalars(
            select(Card).where(Card.account_id == account_id)
            .order_by(Card.created_at.desc())))

    def issue(self, account_id: str, *, category: str = "PHYSICAL",
              network: str = "VISA", customer_name: str | None = None) -> Card:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        if account.account_status != "ACTIVE" or account.account_lifecycle in ("CLOSED", "WRITE_OFF"):
            raise Conflict("cannot issue card on inactive or closed account",
                           code="ACCOUNT_NOT_ACTIVE")
        customer = self.session.get(Customer, account.customer_id)
        holder = customer_name or (customer.customer_full_name if customer else "CARD HOLDER")
        today = clock.today()
        card = Card(
            card_id=new("card"),
            account_id=account_id,
            program_id=account.program_id,
            card_network=network,
            card_category=category,
            card_status="ACTIVATED",
            card_last_four_digits=str(abs(hash(new("card"))) % 9000 + 1000),
            card_expiry_date=today + timedelta(days=365 * 4),
            card_customer_name=holder,
            card_activation_date=datetime.now(timezone.utc),
        )
        self.session.add(card)
        self.session.flush()
        return card

    def activate(self, card_id: str) -> Card:
        card = self.get(card_id)
        if card.card_status in ("PERM_BLOCKED", "EXPIRED"):
            raise Conflict("card cannot be activated", code="CARD_NOT_USABLE",
                           details={"card_status": card.card_status})
        card.card_status = "ACTIVATED"
        card.card_activation_date = datetime.now(timezone.utc)
        self.session.flush()
        return card

    def update_controls(self, card_id: str, **controls) -> Card:
        card = self.get(card_id)
        if card.card_status in ("PERM_BLOCKED", "EXPIRED"):
            raise Conflict("cannot update controls on permanently blocked or expired card",
                           code="CARD_NOT_USABLE")
        for field in ("domestic_atm", "domestic_pos", "domestic_ecom",
                      "domestic_contactless", "international_atm",
                      "international_pos", "international_ecom",
                      "international_contactless", "upi_enabled"):
            val = controls.get(field)
            if val is not None:
                setattr(card, field, bool(val))
        self.session.flush()
        return card

    def replace(self, card_id: str, *, reason: str, charge_fee: bool = False,
                operation_id: str | None = None) -> Card:
        old = self.get(card_id)
        check = self.block_codes.check_action(
            old.account_id, "CARD_REPLACEMENT", card_id=card_id)
        if not check["allowed"]:
            raise Conflict("card replacement blocked by " + str(check.get("denied_by")),
                           code="CARD_REPLACEMENT_BLOCKED", details=check)
        old.card_status = "PERM_BLOCKED"
        old.replacement_reason = reason
        replacement = self.issue(
            old.account_id, category=old.card_category,
            network=old.card_network, customer_name=old.card_customer_name)
        replacement.replaced_card_id = old.card_id
        replacement.replacement_reason = reason
        if charge_fee:
            from cms.services.fees import FeeService
            FeeService(self.session).charge(
                old.account_id, fee_code="CARD_REPLACEMENT_FEE",
                reference=replacement.card_id, operation_id=operation_id)
        self.session.flush()
        return replacement
