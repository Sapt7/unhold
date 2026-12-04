"""Customers and the relationship that owns them.

A ``CustomerRelationship`` is the bank's view of a person: one per client, holding
the UCIC and the primary contact. A ``Customer`` is that relationship's record in
one program. One person with a card and a credit line has one relationship and two
customers.

Identity lives on the relationship, product eligibility on the customer - which is
why a KYC change updates one row, not one row per product.
"""
from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from cms.core.errors import Conflict, IllegalState, NotFound
from cms.core.ids import new
from cms.models import (Account, Client, Customer, CustomerAddress, CustomerConsent,
                        CustomerOvd, CustomerRelationship, Program)


class CustomerService:
    def __init__(self, session: Session):
        self.session = session

    # -- relationship ------------------------------------------------------
    def create_relationship(self, *, client_id: str, full_name: str, mobile: str,
                            external_ref: str | None = None,
                            email: str | None = None) -> CustomerRelationship:
        client = self.session.get(Client, client_id)
        if not client:
            raise NotFound("client not found", details={"client_id": client_id})
        existing = self.session.scalar(
            select(CustomerRelationship).where(
                CustomerRelationship.client_id == client_id,
                CustomerRelationship.primary_mobile == mobile))
        if existing:
            raise Conflict("a relationship with this mobile already exists for the client",
                           code="DUPLICATE_RELATIONSHIP",
                           details={"relationship_id": existing.relationship_id})
        relationship = CustomerRelationship(
            relationship_id=new("relationship"), client_id=client_id,
            external_ref=external_ref, full_name=full_name, primary_mobile=mobile,
            email=email, status="ACTIVE")
        self.session.add(relationship)
        self.session.flush()
        return relationship

    def get_relationship(self, relationship_id: str) -> CustomerRelationship:
        row = self.session.get(CustomerRelationship, relationship_id)
        if not row:
            raise NotFound("relationship not found",
                           details={"relationship_id": relationship_id})
        return row

    # -- customer per program ---------------------------------------------
    def open_customer(self, *, relationship_id: str, program_id: str,
                      first_name: str, last_name: str, mobile: str,
                      title: str | None = None, gender: str | None = None,
                      dob: date | None = None, email: str | None = None,
                      cif: str | None = None,
                      father_name: str | None = None,
                      mother_name: str | None = None,
                      occupation: str | None = None,
                      annual_income_paise: int | None = None,
                      kyc_status: str = "ACTIVE") -> Customer:
        relationship = self.get_relationship(relationship_id)
        program = self.session.get(Program, program_id)
        if not program:
            raise NotFound("program not found", details={"program_id": program_id})
        if program.client_id != relationship.client_id:
            raise IllegalState("program belongs to a different client",
                               code="CLIENT_MISMATCH")

        existing = self.session.scalar(
            select(Customer).where(Customer.relationship_id == relationship_id,
                                   Customer.program_id == program_id))
        if existing:
            raise Conflict("relationship already has a customer in this program",
                           code="DUPLICATE_CUSTOMER",
                           details={"customer_id": existing.customer_id})

        customer = Customer(
            customer_id=new("customer"), relationship_id=relationship_id,
            client_id=relationship.client_id, program_id=program_id,
            customer_cif=cif or f"CIF{uuid.uuid4().hex[:9].upper()}",
            customer_title=title, customer_first_name=first_name,
            customer_last_name=last_name,
            customer_full_name=f"{first_name} {last_name}".strip(),
            customer_dob=dob, customer_gender=gender,
            customer_father_name=father_name,
            customer_mother_name=mother_name,
            customer_occupation=occupation,
            customer_annual_income_paise=annual_income_paise,
            customer_mobile_number=mobile,
            customer_email_id=email, customer_kyc_status=kyc_status,
            customer_status="ACTIVE")
        self.session.add(customer)
        self.session.flush()
        return customer

    def get(self, customer_id: str) -> Customer:
        customer = self.session.get(Customer, customer_id)
        if not customer:
            raise NotFound("customer not found", details={"customer_id": customer_id})
        return customer

    def search(self, query: str | None, *, limit: int = 25) -> list[Customer]:
        stmt = select(Customer)
        if query and query.strip():
            q = f"%{query.strip()}%"
            stmt = stmt.join(CustomerRelationship).where(or_(
                Customer.customer_full_name.ilike(q),
                Customer.customer_mobile_number.ilike(q),
                Customer.customer_cif.ilike(q),
                CustomerRelationship.external_ref.ilike(q)))
        return list(self.session.scalars(
            stmt.order_by(Customer.created_at.desc()).limit(limit)))

    # -- profile -----------------------------------------------------------
    def profile(self, customer_id: str) -> dict:
        from cms.models import AccountLimits, Product
        from cms.services.ledger import LedgerService

        customer = self.get(customer_id)
        relationship = self.get_relationship(customer.relationship_id)
        siblings = list(self.session.scalars(
            select(Customer).where(Customer.relationship_id == customer.relationship_id)
            .order_by(Customer.created_at)))
        sibling_ids = [s.customer_id for s in siblings]
        accounts = list(self.session.scalars(
            select(Account).where(Account.customer_id.in_(sibling_ids))
            .order_by(Account.created_at)))
        addresses = list(self.session.scalars(
            select(CustomerAddress).where(CustomerAddress.customer_id.in_(sibling_ids))))
        ovds = list(self.session.scalars(
            select(CustomerOvd).where(CustomerOvd.customer_id.in_(sibling_ids))))
        consents = list(self.session.scalars(
            select(CustomerConsent).where(CustomerConsent.customer_id.in_(sibling_ids))
            .order_by(CustomerConsent.customer_consent_timestamp.desc())))

        programs = {p.program_id: p for p in self.session.scalars(select(Program))}
        products = {p.product_id: p for p in self.session.scalars(select(Product))}
        ledger = LedgerService(self.session)
        account_views = []
        for account in accounts:
            balance = ledger.balance(account.account_id)
            prog = programs.get(account.program_id)
            prod = products.get(prog.product_id) if prog else None
            lim = self.session.scalar(
                select(AccountLimits).where(AccountLimits.account_id == account.account_id))
            account_views.append({
                "account_id": account.account_id,
                "account_number": account.account_number,
                "customer_id": account.customer_id,
                "program_id": account.program_id,
                "program_name": prog.program_name if prog else account.program_id,
                "product_type": prod.product_type if prod else None,
                "product_name": prod.product_name if prod else None,
                "account_status": account.account_status,
                "account_lifecycle": account.account_lifecycle,
                "currency": account.currency,
                "bill_type": account.bill_type,
                "total_limit_paise": lim.account_allocated_limit if lim else 0,
                "open_to_buy_paise": lim.open_to_buy if lim else 0,
                "balance": balance.to_dict(),
                "last_activity_at": None,
            })
        return {"customer": customer, "relationship": relationship,
                "customers": siblings, "accounts": account_views,
                "addresses": addresses, "ovds": ovds, "consents": consents}

    # -- support data ------------------------------------------------------
    def add_address(self, customer_id: str, *, address_type: str, line1: str,
                    city: str, state: str, pincode: str,
                    line2: str | None = None) -> CustomerAddress:
        self.get(customer_id)
        if len(pincode) != 6 or not pincode.isdigit():
            raise IllegalState("pincode must be six digits", code="INVALID_PINCODE")
        existing = self.session.scalar(
            select(CustomerAddress).where(
                CustomerAddress.customer_id == customer_id,
                CustomerAddress.customer_address_type == address_type))
        if existing:
            raise Conflict("address of this type already exists",
                           code="DUPLICATE_ADDRESS")
        address = CustomerAddress(
            customer_address_id=new("address"), customer_id=customer_id,
            customer_address_type=address_type, customer_address_line1=line1,
            customer_address_line2=line2, customer_address_city=city,
            customer_address_state=state, customer_address_pincode=pincode)
        self.session.add(address)
        self.session.flush()
        return address

    def add_ovd(self, customer_id: str, *, doc_type: str, masked_number: str,
                valid_till: date | None = None) -> CustomerOvd:
        self.get(customer_id)
        ovd = CustomerOvd(customer_ovd_id=new("ovd"), customer_id=customer_id,
                          customer_ovd_id_type=doc_type,
                          customer_ovd_id_number_masked=masked_number,
                          customer_ovd_valid_till=valid_till)
        self.session.add(ovd)
        self.session.flush()
        return ovd

    def record_consent(self, customer_id: str, *, program_id: str, consent_type: str,
                       version: int = 1, remarks: str | None = None) -> CustomerConsent:
        self.get(customer_id)
        consent = CustomerConsent(
            customer_consent_id=new("consent"), customer_id=customer_id,
            program_id=program_id, customer_consent_type=consent_type,
            customer_consent_version=version, remarks=remarks)
        self.session.add(consent)
        self.session.flush()
        return consent
