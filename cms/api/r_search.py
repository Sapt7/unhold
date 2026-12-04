"""Resolve a numeric id to the record it names.

One global counter means a number identifies exactly one record, so a single
lookup can answer "what is 1042?" without the caller knowing the type.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.api.aliasing import ALIASES
from cms.api.deps import db

router = APIRouter(tags=["Search"])

#: kind -> (model, number column, primary-key column), derived from the URL alias
#: table so the two can never drift apart.
LOOKUPS = tuple(
    (model, number_attribute, id_attribute, canonical)
    for _segment, (model, number_attribute, id_attribute, canonical)
    in ALIASES.items()
)


@router.get("/search", summary="Find a record by its numeric id")
def search(q: str = Query(min_length=1), session: Session = Depends(db)):
    text = q.strip().lstrip("#")
    if not text.isdigit():
        return {"query": q, "match": None, "reason": "not a numeric id"}
    number = int(text)
    for model, attribute, id_attribute, kind in LOOKUPS:
        row = session.scalar(select(model).where(getattr(model, attribute) == number))
        if row:
            segment = next((key for key, value in ALIASES.items()
                            if value[0] is model), None)
            return {"query": q, "match": {
                "kind": kind, "number": number,
                "record_id": getattr(row, id_attribute, None),
                "url": f"/api/cms/v1/{segment}/{number}" if segment else None,
                "account_id": getattr(row, "account_id", None),
                "customer_id": getattr(row, "customer_id", None),
            }, "reason": None}
    return {"query": q, "match": None, "reason": "no record with that number"}
