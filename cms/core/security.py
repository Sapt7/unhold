"""Caller identity and authorisation.

Two controls, both off by default so the local demo still runs:

* **Signed actor.** When ``CMS_ACTOR_SECRET`` is set, every request must carry
  ``X-Actor`` and ``X-Actor-Signature`` = HMAC-SHA256(secret, actor). Without it a
  caller could claim to be anyone by setting one header.
* **Server-side RBAC.** When ``CMS_ENFORCE_RBAC`` is set, a route guarded by
  ``require_module`` refuses callers whose role does not enable that module.

The console's own checks are a convenience; these are the ones that decide.
"""
from __future__ import annotations

import hashlib
import hmac

from fastapi import Depends, Header
from sqlalchemy.orm import Session

from cms.core.config import settings
from cms.core.db import get_session
from cms.core.errors import ApiError


class Unauthenticated(ApiError):
    status_code = 401
    code = "UNAUTHENTICATED"


class Forbidden(ApiError):
    status_code = 403
    code = "FORBIDDEN"


def _signature(secret: str, actor: str) -> str:
    return hmac.new(secret.encode(), actor.encode(), hashlib.sha256).hexdigest()


def authenticate(
    x_actor: str | None = Header(default=None, alias="X-Actor"),
    x_actor_signature: str | None = Header(default=None, alias="X-Actor-Signature"),
) -> str:
    """Resolve the caller. Fails closed when a secret is configured."""
    actor = x_actor or "crm.agent"
    secret = settings.actor_secret
    if not secret:
        return actor
    if not x_actor_signature or not hmac.compare_digest(
            x_actor_signature, _signature(secret, actor)):
        raise Unauthenticated(
            "a valid X-Actor-Signature is required",
            details={"actor": actor,
                     "hint": "X-Actor-Signature = HMAC-SHA256(CMS_ACTOR_SECRET, actor)"})
    return actor


def permissions_for(session: Session, actor: str) -> dict[str, dict]:
    """The actor's effective permissions, or empty for an unknown actor."""
    from cms.services.rbac import RbacService

    service = RbacService(session)
    user = service.user_by_code(actor)
    if not user:
        return {}
    return service.serialize_user(user)["permissions"]


def require_module(module_key: str):
    """Route guard: the caller's role must enable this module."""

    def dependency(actor: str = Depends(authenticate),
                   session: Session = Depends(get_session)) -> str:
        if not settings.enforce_rbac:
            return actor
        permissions = permissions_for(session, actor)
        if not permissions.get(module_key, {}).get("enabled"):
            raise Forbidden(
                f"{actor} does not have the {module_key} module",
                details={"module": module_key, "actor": actor})
        return actor

    return dependency


def require_feature(module_key: str, feature_key: str):
    def dependency(actor: str = Depends(authenticate),
                   session: Session = Depends(get_session)) -> str:
        if not settings.enforce_rbac:
            return actor
        permissions = permissions_for(session, actor)
        module = permissions.get(module_key, {})
        if not (module.get("enabled") and module.get("features", {}).get(feature_key)):
            raise Forbidden(
                f"{actor} does not have {module_key}.{feature_key}",
                details={"module": module_key, "feature": feature_key,
                         "actor": actor})
        return actor

    return dependency
