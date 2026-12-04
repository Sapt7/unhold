"""Custom column types.

SQLite (and some drivers) hand back naive datetimes even for
``DateTime(timezone=True)``. Comparing a naive value to an aware ``now()`` raises
TypeError - and it only surfaces on a second request, when the row is loaded from
the database rather than the identity map. ``UTCDateTime`` normalises both
directions so stored instants are always aware UTC.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def process_result_value(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
