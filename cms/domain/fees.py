"""Fee and charge type registry.

Ten types, each with the computation methods it will accept. Two are fixed by
the product specification and cannot be reconfigured:

* **LPC** (late payment charge) - slab based only.
* **FC** (financial charge) - percentage of overdue only.

The rest are configurable by the programme, provided the method makes sense for
the base it is computed on. This is enforced when the fee policy is created, not
when a fee is charged - an invalid programme configuration should never be
storable.
"""
from __future__ import annotations

from dataclasses import dataclass

from cms.domain.enums import FeeClass, FeeMethod, FeeType


@dataclass(frozen=True)
class FeeTypeDef:
    fee_type: FeeType
    label: str
    fee_class: FeeClass
    allowed_methods: tuple[FeeMethod, ...]
    base_basis: str
    fixed_computation: bool = False


_F = FeeMethod.FLAT
_P = FeeMethod.PERCENTAGE
_S = FeeMethod.SLAB

TYPES: dict[FeeType, FeeTypeDef] = {
    FeeType.FOREIGN_CURRENCY_MARKUP: FeeTypeDef(
        FeeType.FOREIGN_CURRENCY_MARKUP, "Foreign currency markup", FeeClass.CHARGE,
        (_F, _P, _S), "debit amount of the international transaction"),
    FeeType.CONVENIENCE_FEE: FeeTypeDef(
        FeeType.CONVENIENCE_FEE, "Convenience fee", FeeClass.FEE,
        (_F, _P, _S), "total debits in the billing cycle"),
    FeeType.LOAN_PROCESSING_FEE: FeeTypeDef(
        FeeType.LOAN_PROCESSING_FEE, "Loan processing fee", FeeClass.FEE,
        (_F, _P, _S), "loan principal"),
    FeeType.LOAN_FORECLOSURE_FEE: FeeTypeDef(
        FeeType.LOAN_FORECLOSURE_FEE, "Loan foreclosure fee", FeeClass.FEE,
        (_F, _P, _S), "outstanding principal at foreclosure"),
    FeeType.LOAN_CANCELLATION_FEE: FeeTypeDef(
        FeeType.LOAN_CANCELLATION_FEE, "Loan cancellation fee", FeeClass.FEE,
        (_F, _P, _S), "loan principal"),
    FeeType.CARD_REPLACEMENT_FEE: FeeTypeDef(
        FeeType.CARD_REPLACEMENT_FEE, "Card replacement fee", FeeClass.FEE,
        (_F, _P, _S), "notional replacement cost"),
    FeeType.LATE_PAYMENT_CHARGE: FeeTypeDef(
        FeeType.LATE_PAYMENT_CHARGE, "Late payment charge", FeeClass.CHARGE,
        (_S,), "outstanding amount due", fixed_computation=True),
    FeeType.FINANCIAL_CHARGE: FeeTypeDef(
        FeeType.FINANCIAL_CHARGE, "Financial charge", FeeClass.CHARGE,
        (_P,), "overdue amount", fixed_computation=True),
    FeeType.JOINING_FEE: FeeTypeDef(
        FeeType.JOINING_FEE, "Joining fee", FeeClass.FEE,
        (_F, _P, _S), "sanctioned limit"),
    FeeType.ANNUAL_MEMBERSHIP_FEE: FeeTypeDef(
        FeeType.ANNUAL_MEMBERSHIP_FEE, "Annual membership fee", FeeClass.FEE,
        (_F, _P, _S), "sanctioned limit"),
}

#: GST applies to every fee and to EMI interest.
DEFAULT_GST_BP = 1800


def definition(fee_type: str | FeeType) -> FeeTypeDef:
    key = FeeType(fee_type)
    return TYPES[key]


def allowed_methods(fee_type: str | FeeType) -> tuple[FeeMethod, ...]:
    return definition(fee_type).allowed_methods


def default_class(fee_type: str | FeeType) -> FeeClass:
    return definition(fee_type).fee_class
