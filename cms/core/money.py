"""Money handling.

All authoritative amounts are integer **paise**. Binary floats are never used for
money, and no arithmetic happens on formatted strings. This is deliberately
strict: rounding disagreements between the quote and the ledger are the most
common way a financial demo becomes untrustworthy.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

PAISE = Decimal("0.01")


class MoneyError(ValueError):
    pass


def to_paise(value: Decimal | str | int | float) -> int:
    """Convert a rupee amount to integer paise, half-up."""
    if isinstance(value, bool):
        raise MoneyError("boolean is not an amount")
    if isinstance(value, int):
        return value * 100
    if isinstance(value, float):
        # Accepted only at the boundary (JSON); converted through str to avoid
        # inheriting the float's binary representation.
        try:
            value = Decimal(str(value))
        except InvalidOperation as exc:
            raise MoneyError(f"invalid amount {value!r}") from exc
    elif isinstance(value, str):
        try:
            value = Decimal(value.strip())
        except InvalidOperation as exc:
            raise MoneyError(f"invalid amount {value!r}") from exc
    elif not isinstance(value, Decimal):
        raise MoneyError(f"unsupported amount type {type(value)!r}")
    if not value.is_finite():
        raise MoneyError(f"amount must be finite, got {value!r}")
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def to_rupees(paise: int) -> Decimal:
    return (Decimal(paise) / 100).quantize(PAISE)


def fmt(paise: int) -> str:
    """Canonical wire format: fixed 2 decimals, no exponent."""
    return str(to_rupees(paise))


def bp(amount_paise: int, basis_points: int) -> int:
    """Apply a basis-point rate (1800 = 18%) with half-up rounding."""
    return int(
        (Decimal(amount_paise) * Decimal(basis_points) / Decimal(10000)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )


def pct_of(amount_paise: int, numerator: int, denominator: int = 100) -> int:
    return int(
        (Decimal(amount_paise) * Decimal(numerator) / Decimal(denominator)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
