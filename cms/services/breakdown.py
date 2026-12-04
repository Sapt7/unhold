"""What an unpaid bill is made of.

The split is read from the ledger entries attached to the bill, so it is exact:
a fee that was partly paid shows its remainder rather than a percentage of a
total. Used by delinquency (bucket balances) and by repayment apportionment
(which component the money pays off).
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.models import Bill, LedgerEntry

#: The components a receivable can be made of, in default repayment order.
COMPONENTS = ("gst", "fee", "charge", "emi_interest", "emi_principal",
              "cash_principal", "principal")

#: Taxes first, then fees and charges together, then interest, then the principal
#: buckets. Each tier is cleared FIFO across bills before the next tier starts.
DEFAULT_TIERS: tuple[tuple[str, ...], ...] = (
    ("gst",),
    ("fee", "charge"),
    ("emi_interest",),
    ("emi_principal",),
    ("cash_principal",),
    ("principal",),
)

#: Component -> the receivable ledger that carries it.
LEDGER_OF_COMPONENT = {
    "gst": "GST_RECEIVABLE",
    "fee": "FEE_RECEIVABLE",
    "charge": "CHARGE_RECEIVABLE",
    "emi_interest": "EMI_INTEREST_RECEIVABLE",
    "emi_principal": "EMI_DUE_PRINCIPAL",
    "cash_principal": "CASH_PRINCIPAL",
    "principal": "PRINCIPAL",
}


def empty_components() -> dict[str, int]:
    return dict.fromkeys(COMPONENTS, 0)


def component_of(entry: LedgerEntry) -> str:
    """Which component an entry belongs to, derived directly from its dedicated ledger book."""
    if entry.ledger_code in ("EMI_PRINCIPAL", "EMI_DUE_PRINCIPAL"):
        return "emi_principal"
    if entry.ledger_code == "CASH_PRINCIPAL":
        return "cash_principal"
    if entry.ledger_code == "EMI_INTEREST_RECEIVABLE":
        return "emi_interest"
    if entry.ledger_code == "GST_RECEIVABLE":
        return "gst"
    if entry.ledger_code == "FEE_RECEIVABLE":
        return "fee"
    if entry.ledger_code == "CHARGE_RECEIVABLE":
        return "charge"
    component = (entry.component or "").upper()
    if component == "EMI":
        return "emi_principal"
    if component == "INTEREST":
        return "emi_interest"
    if component == "TAX":
        return "gst"
    if component == "FEE":
        return "fee"
    if component == "CHARGE":
        return "charge"
    return "principal"


def bill_breakdown(session: Session, bill: Bill) -> dict[str, int]:
    """Outstanding per component on one bill, after money already applied."""
    entries = list(session.scalars(
        select(LedgerEntry).where(LedgerEntry.bill_id == bill.bill_id)))
    gross = empty_components()
    direct = empty_components()
    pool = 0
    for entry in entries:
        key = component_of(entry)
        if entry.due_amount_paise > 0:
            gross[key] += entry.due_amount_paise
        elif entry.due_amount_paise < 0:
            if (entry.component or "").upper() == "PAYMENT":
                pool += -entry.due_amount_paise
            else:
                # reclassifications and waivers reduce the component they belong
                # to; they are not cash applied to the bill
                direct[key] += -entry.due_amount_paise

    outstanding = {c: max(0, gross[c] - direct[c]) for c in COMPONENTS}
    remaining = min(pool, sum(outstanding.values()))
    for component in COMPONENTS:
        if remaining <= 0:
            break
        relief = min(outstanding[component], remaining)
        outstanding[component] -= relief
        remaining -= relief
    return outstanding


def unpaid_bills(session: Session, account_id: str) -> list[Bill]:
    bills = list(session.scalars(
        select(Bill).where(Bill.account_id == account_id,
                           Bill.bill_status.in_(["UNPAID", "MINIMUM_PAID", "OVERDUE",
                                                 "OVERDUE_MINIMUM_PAID", "CARRY_FORWARD",
                                                 "GENERATED", "PARTIALLY_PAID"]))
        .order_by(Bill.statement_date, Bill.bill_number)))
    return [b for b in bills if sum(bill_breakdown(session, b).values()) > 0]
