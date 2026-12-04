"""Numeric aliases in URLs.

The canonical key stays the prefixed UUID because foreign keys depend on it. Every
URL segment that names a record can also be its numeric id, so an operator can
paste `#185` into the address bar and land on the bill.

Resolution happens in middleware, before routing, by rewriting the path segment to
the canonical id. One rule: a numeric segment directly after a known collection
segment is an alias.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.models import (Account, Authorisation, Bill, BillingCycle, Client,
                        Customer, CustomerRelationship, Dispute, FeeCharge,
                        LedgerEntry, LedgerVoucher, Loan, LoanInstallment, Policy,
                        Program,
                        ServiceRequest, Settlement, UpiHandle)

#: URL collection segment -> (model, number column, primary-key column, kind)
ALIASES: dict[str, tuple] = {
    "clients": (Client, "client_number", "client_id", "client"),
    "relationships": (CustomerRelationship, "relationship_number", "relationship_id", "relationship"),
    "programs": (Program, "program_number", "program_id", "program"),
    "policies": (Policy, "policy_number", "policy_id", "policy"),
    "accounts": (Account, "account_number", "account_id", "account"),
    "customers": (Customer, "customer_number", "customer_id", "customer"),
    "bills": (Bill, "bill_reference", "bill_id", "bill"),
    "transactions": (LedgerEntry, "transaction_number", "entry_id", "transaction"),
    "loans": (Loan, "loan_number", "loan_id", "loan"),
    "emis": (LoanInstallment, "emi_number", "installment_id", "emi"),
    "service-requests": (ServiceRequest, "request_number", "service_request_id", "service_request"),
    "disputes": (Dispute, "dispute_number", "dispute_id", "dispute"),
    "fee-charges": (FeeCharge, "charge_number", "fee_charge_id", "fee_charge"),
    "settlements": (Settlement, "settlement_number", "settlement_id", "settlement"),
    "authorisations": (Authorisation, "authorisation_number", "authorisation_id", "authorisation"),
    "vouchers": (LedgerVoucher, "voucher_number", "voucher_id", "voucher"),
    "upi-handles": (UpiHandle, "upi_handle_number", "upi_handle_id", "upi_handle"),
    "billing-cycles": (BillingCycle, "cycle_reference", "billing_cycle_id", "billing_cycle"),
}


def resolve(session: Session, kind: str, number: int) -> str | None:
    entry = ALIASES.get(kind)
    if not entry:
        return None
    model, number_attribute, id_attribute = entry[0], entry[1], entry[2]
    return session.scalar(
        select(getattr(model, id_attribute)).where(
            getattr(model, number_attribute) == number))


def rewrite(path: str, session: Session) -> str | None:
    """Return the path with numeric aliases replaced, or None if nothing changed."""
    parts = path.split("/")
    changed = False
    for index in range(len(parts) - 1):
        kind, value = parts[index], parts[index + 1]
        if kind in ALIASES and value.isdigit():
            canonical = resolve(session, kind, int(value))
            if canonical:
                parts[index + 1] = canonical
                changed = True
    return "/".join(parts) if changed else None
