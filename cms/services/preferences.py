"""The customer's preferred language for calls and chats.

The preference belongs to the person, so setting it updates every product they
hold under the same customer relationship.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import NotFound, ValidationFailed
from cms.domain import languages
from cms.models import Account, Customer


class PreferenceService:
    def __init__(self, session: Session):
        self.session = session

    def _customer(self, account_id: str) -> Customer:
        account = self.session.get(Account, account_id)
        customer = self.session.get(Customer, account.customer_id) if account else None
        if not customer:
            raise NotFound("account not found", details={"account_id": account_id})
        return customer

    def language(self, account_id: str) -> dict:
        customer = self._customer(account_id)
        code = languages.normalise(customer.customer_preferred_language)
        lang = languages.get(code)
        return {"account_id": account_id, "language": lang.code, "label": lang.label,
                "native": lang.native, "is_default": code is None}

    def preferred_code(self, account_id: str) -> str | None:
        account = self.session.get(Account, account_id)
        customer = self.session.get(Customer, account.customer_id) if account else None
        return languages.normalise(customer.customer_preferred_language) if customer else None

    def set_language(self, account_id: str, language: str, *, actor: str) -> dict:
        code = languages.normalise(language)
        if not code:
            raise ValidationFailed("That language is not supported",
                                   code="UNSUPPORTED_LANGUAGE",
                                   details={"supported": list(languages.LANGUAGES)})
        customer = self._customer(account_id)
        for c in self.session.scalars(select(Customer).where(
                Customer.relationship_id == customer.relationship_id)):
            c.customer_preferred_language = code
        from cms.services.ledger import record_operation

        record_operation(self.session, "LANGUAGE_PREFERENCE", actor=actor,
                         account_id=account_id, payload={"language": code},
                         result={"customer_id": customer.customer_id})
        self.session.flush()
        return self.language(account_id)
