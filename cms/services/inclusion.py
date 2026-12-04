"""Which postings consume the credit limit.

A program decides whether fees, charges, EMI interest and their GST reduce Open
To Buy when they are posted. Some issuers let a fee ride on the statement without
touching the limit; others treat it exactly like a purchase. It is a policy
decision, not a code decision.

Defaults to "included" when no policy is attached: a charge that does not consume
limit is the more surprising behaviour, so it has to be asked for explicitly.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from cms.domain.enums import PolicyCategory
from cms.services.policy import PolicyEngine

POLICY_CODE = "LIMIT_INCLUSION"

DEFAULTS = {"fees": True, "charges": True, "emi_interest": True, "gst": True}


def settings(session: Session, program_id: str) -> dict[str, bool]:
    policy = PolicyEngine(session).optional(program_id, POLICY_CODE,
                                            category=PolicyCategory.LIMIT.value)
    if not policy:
        return dict(DEFAULTS)
    return {key: bool(policy.rules.get(key, True)) for key in DEFAULTS}


def includes(session: Session, program_id: str, *keys: str) -> bool:
    resolved = settings(session, program_id)
    return all(resolved.get(key, True) for key in keys)
