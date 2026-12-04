from decimal import Decimal

import pytest

from cms.core.money import MoneyError, bp, fmt, pct_of, to_paise, to_rupees


def test_paise_conversion_is_exact():
    assert to_paise("1250.00") == 125000
    assert to_paise(Decimal("0.01")) == 1
    assert to_paise(999.999) == 100000  # half-up at the paise boundary
    assert to_paise(0) == 0


def test_float_is_not_trusted():
    # 0.1 + 0.2 style error must not survive conversion
    assert to_paise(0.1 + 0.2) == 30


def test_boolean_rejected():
    with pytest.raises(MoneyError):
        to_paise(True)


def test_formatting_round_trip():
    assert fmt(125000) == "1250.00"
    assert to_rupees(1) == Decimal("0.01")


def test_basis_points_round_half_up():
    assert bp(100000, 1800) == 18000      # 18% of 1000.00
    assert bp(333, 500) == 17             # 5% of 3.33 -> 0.1665 -> 17p
    assert bp(99, 1800) == 18             # 17.82 -> 18


def test_percentage_helper():
    assert pct_of(6695000, 500, 10000) == 334750
    assert pct_of(12345, 100, 10000) == 123
