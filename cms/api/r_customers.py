from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.api import serializers as s
from cms.api.deps import actor, db, idempotency_key, run_operation
from cms.core.errors import NotFound
from cms.models import Customer
from cms.schemas import (AddressCreate, ConsentCreate, CustomerOpen, OvdCreate,
                         RelationshipCreate)
from cms.services.customers import CustomerService

router = APIRouter(tags=["Customer Management"])


# ---- relationship ---------------------------------------------------------
@router.post("/relationships", status_code=201,
             summary="Create a client-wise customer relationship")
def create_relationship(payload: RelationshipCreate, session: Session = Depends(db),
                        actor_name: str = Depends(actor),
                        key: str | None = Depends(idempotency_key)):
    def work(op):
        relationship = CustomerService(session).create_relationship(
            client_id=payload.client_id, full_name=payload.full_name,
            mobile=payload.primary_mobile, external_ref=payload.external_ref,
            email=payload.email)
        return {"relationship": s.relationship(relationship)}

    return run_operation(session, operation_type="RELATIONSHIP_CREATE", key=key,
                         payload=payload.model_dump(mode="json"),
                         actor_name=actor_name, account_id=None, fn=work)


@router.get("/relationships/{relationship_id}", summary="Relationship and its customers")
def get_relationship(relationship_id: str, session: Session = Depends(db)):
    service = CustomerService(session)
    relationship = service.get_relationship(relationship_id)
    customers = list(session.scalars(
        select(Customer).where(Customer.relationship_id == relationship_id)))
    return {"relationship": s.relationship(relationship),
            "customers": [s.customer(c) for c in customers]}


# ---- customer (per program) ----------------------------------------------
@router.post("/customers", status_code=201,
             summary="Open a customer record for a relationship in a program")
def open_customer(payload: CustomerOpen, session: Session = Depends(db),
                  actor_name: str = Depends(actor),
                  key: str | None = Depends(idempotency_key)):
    def work(op):
        customer = CustomerService(session).open_customer(
            relationship_id=payload.relationship_id, program_id=payload.program_id,
            first_name=payload.first_name, last_name=payload.last_name,
            mobile=payload.mobile, title=payload.title, gender=payload.gender,
            dob=payload.dob, email=payload.email, cif=payload.cif)
        return {"customer": s.customer(customer)}

    return run_operation(session, operation_type="CUSTOMER_OPEN", key=key,
                         payload=payload.model_dump(mode="json"),
                         actor_name=actor_name, account_id=None, fn=work)


@router.get("/customers/{ref}/accounts",
            summary="Accounts for a customer by customer_id, CIF, or external_ref")
def list_customer_accounts(ref: str, session: Session = Depends(db)):
    from cms.models import Account, CustomerRelationship
    customer = session.get(Customer, ref) or session.scalar(
        select(Customer).where(Customer.customer_cif == ref))
    if customer:
        accounts = list(session.scalars(
            select(Account).where(Account.customer_id == customer.customer_id)))
    else:
        rel = session.scalar(
            select(CustomerRelationship).where(CustomerRelationship.external_ref == ref))
        if not rel:
            raise NotFound("customer not found", details={"ref": ref})
        cust_ids = [c.customer_id for c in session.scalars(
            select(Customer).where(Customer.relationship_id == rel.relationship_id))]
        accounts = list(session.scalars(
            select(Account).where(Account.customer_id.in_(cust_ids)))) if cust_ids else []
    return {"ref": ref, "items": [s.account(a) for a in accounts], "count": len(accounts)}


@router.get("/customers", summary="Search customers")
def search_customers(q: str | None = Query(default=None),
                     limit: int = Query(default=25, le=100),
                     session: Session = Depends(db)):
    rows = CustomerService(session).search(q, limit=limit)
    return {"items": [s.customer(c) for c in rows], "count": len(rows)}


@router.get("/customers/{customer_id}", summary="Customer detail")
def get_customer(customer_id: str, session: Session = Depends(db)):
    return s.customer(CustomerService(session).get(customer_id))


@router.get("/customers/{customer_id}/profile", summary="Customer 360")
def get_profile(customer_id: str, session: Session = Depends(db)):
    profile = CustomerService(session).profile(customer_id)
    return {
        "customer": s.customer(profile["customer"]),
        "relationship": s.relationship(profile["relationship"]),
        "customers": [s.customer(c) for c in profile["customers"]],
        "accounts": profile["accounts"],
        "addresses": [s.address(a) for a in profile["addresses"]],
        "ovds": [{"ovd_id": o.customer_ovd_id, "type": o.customer_ovd_id_type,
                  "masked_number": o.customer_ovd_id_number_masked,
                  "valid_till": o.customer_ovd_valid_till.isoformat()
                  if o.customer_ovd_valid_till else None}
                 for o in profile["ovds"]],
        "consents": [{"consent_id": c.customer_consent_id, "type": c.customer_consent_type,
                      "version": c.customer_consent_version,
                      "timestamp": c.customer_consent_timestamp.isoformat()}
                     for c in profile["consents"]],
    }


@router.post("/customers/{customer_id}/addresses", status_code=201)
def add_address(customer_id: str, payload: AddressCreate, session: Session = Depends(db)):
    address = CustomerService(session).add_address(
        customer_id, address_type=payload.address_type, line1=payload.line1,
        line2=payload.line2, city=payload.city, state=payload.state,
        pincode=payload.pincode)
    return s.address(address)


@router.post("/customers/{customer_id}/ovds", status_code=201)
def add_ovd(customer_id: str, payload: OvdCreate, session: Session = Depends(db)):
    ovd = CustomerService(session).add_ovd(
        customer_id, doc_type=payload.doc_type, masked_number=payload.masked_number,
        valid_till=payload.valid_till)
    return {"ovd_id": ovd.customer_ovd_id, "type": ovd.customer_ovd_id_type,
            "masked_number": ovd.customer_ovd_id_number_masked}


@router.post("/customers/{customer_id}/consents", status_code=201)
def add_consent(customer_id: str, payload: ConsentCreate, session: Session = Depends(db)):
    service = CustomerService(session)
    customer = service.get(customer_id)
    consent = service.record_consent(customer_id, program_id=customer.program_id,
                                     consent_type=payload.consent_type,
                                     version=payload.version, remarks=payload.remarks)
    return {"consent_id": consent.customer_consent_id,
            "type": consent.customer_consent_type,
            "timestamp": consent.customer_consent_timestamp.isoformat()}


# ---- beneficiary bank accounts (for surplus withdrawal) ------------------
from pydantic import BaseModel, Field


class BeneficiaryCreate(BaseModel):
    account_holder_name: str = Field(min_length=2, max_length=140)
    bank_name: str = Field(min_length=2, max_length=120)
    account_number: str = Field(min_length=6, max_length=32)
    ifsc_code: str = Field(min_length=11, max_length=11)
    account_type: str = "SAVINGS"


def _serialize_beneficiary(b) -> dict:
    return {
        "beneficiary_id": b.beneficiary_id,
        "number": b.beneficiary_number,
        "relationship_id": b.relationship_id,
        "customer_id": b.customer_id,
        "account_holder_name": b.account_holder_name,
        "bank_name": b.bank_name,
        "account_number_masked": b.account_number_masked,
        "account_number_last4": b.account_number_last4,
        "ifsc_code": b.ifsc_code,
        "account_type": b.account_type,
        "status": b.status,
    }


@router.get("/customers/{customer_id}/beneficiaries",
            summary="List saved beneficiary bank accounts for this customer relationship")
def list_beneficiaries(customer_id: str, session: Session = Depends(db)):
    from cms.models import BeneficiaryBankAccount

    customer = CustomerService(session).get(customer_id)
    rows = list(session.scalars(
        select(BeneficiaryBankAccount).where(
            BeneficiaryBankAccount.relationship_id == customer.relationship_id,
            BeneficiaryBankAccount.status == "ACTIVE")
        .order_by(BeneficiaryBankAccount.created_at.desc())))
    return {"items": [_serialize_beneficiary(r) for r in rows], "count": len(rows)}


@router.post("/customers/{customer_id}/beneficiaries", status_code=201,
             summary="Register a new beneficiary bank account for surplus transfers")
def add_beneficiary(customer_id: str, payload: BeneficiaryCreate,
                    session: Session = Depends(db),
                    actor_name: str = Depends(actor),
                    key: str | None = Depends(idempotency_key)):
    from cms.core.ids import new
    from cms.models import BeneficiaryBankAccount

    def work(op):
        customer = CustomerService(session).get(customer_id)
        raw = payload.account_number.strip().replace(" ", "")
        last4 = raw[-4:]
        masked = ("X" * max(4, len(raw) - 4)) + last4
        ben = BeneficiaryBankAccount(
            beneficiary_id=new("beneficiary"),
            relationship_id=customer.relationship_id,
            customer_id=customer.customer_id,
            account_holder_name=payload.account_holder_name.strip(),
            bank_name=payload.bank_name.strip(),
            account_number_masked=masked,
            account_number_last4=last4,
            ifsc_code=payload.ifsc_code.strip().upper(),
            account_type=(payload.account_type or "SAVINGS").upper(),
            status="ACTIVE",
        )
        session.add(ben)
        session.flush()
        return {"beneficiary": _serialize_beneficiary(ben)}

    return run_operation(session, operation_type="BENEFICIARY_ADD", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "customer_id": customer_id},
                         actor_name=actor_name, account_id=None, fn=work)
