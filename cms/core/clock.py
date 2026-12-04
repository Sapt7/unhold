"""The effective system date.

Business processing happens on a *value date*, which is not necessarily the wall
clock: a simulation runs on its own calendar, and a batch re-runs against the date
being processed. Services ask the clock rather than calling ``date.today()`` so the
value date can be set once, for the whole unit of work, without threading a
parameter through every signature.

The clock is a ``ContextVar``: nested contexts restore cleanly, and concurrent
requests cannot see each other's date.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date

_value_date: ContextVar[date | None] = ContextVar("value_date", default=None)


def today() -> date:
    """The effective system date: the overridden value date, else the wall clock."""
    return _value_date.get() or date.today()


def value_date() -> date | None:
    return _value_date.get()


@contextmanager
def at(day: date):
    """Run a block with the system date set to ``day``."""
    token = _value_date.set(day)
    try:
        yield day
    finally:
        _value_date.reset(token)
