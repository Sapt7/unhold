"""Block codes.

Two properties make this module trustworthy:

* **Permanent is structural, not policy.** `remove()` refuses a permanent code
  before any policy is consulted, so no approval path, prompt or API caller can
  clear a fraud or write-off block.
* **One effective restriction set.** Several codes can be active at once; the
  highest-priority code decides the effective function matrix, while the response
  still reports every applied code and its source. "Why was my card declined" is
  answerable from one call.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import Conflict, NotFound, PolicyDenied
from cms.core.ids import new
from cms.models import (Account, AppliedBlockCode, BlockCode, BlockCodeAudit, Card)

# Lower number = higher precedence.
SYSTEM_ACTOR = "system"


class BlockCodeService:
    def __init__(self, session: Session):
        self.session = session

    # ---- definitions -----------------------------------------------------
    def list_definitions(self, program_id: str) -> list[BlockCode]:
        return list(self.session.scalars(
            select(BlockCode).where(BlockCode.program_id == program_id)
            .order_by(BlockCode.block_code_priority)))

    def definition(self, program_id: str, alias: str) -> BlockCode:
        code = self.session.scalar(
            select(BlockCode).where(BlockCode.program_id == program_id,
                                    BlockCode.block_code_alias_name == alias))
        if not code:
            raise NotFound("block code not found",
                           details={"program_id": program_id, "alias": alias})
        return code

    # ---- state -----------------------------------------------------------
    def active_codes(self, account_id: str) -> list[AppliedBlockCode]:
        return list(self.session.scalars(
            select(AppliedBlockCode).where(
                AppliedBlockCode.account_id == account_id,
                AppliedBlockCode.status == "ACTIVE")
            .order_by(AppliedBlockCode.entry_timestamp)))

    def effective(self, account_id: str, *, card_id: str | None = None) -> dict:
        """Resolve the effective restriction set from all active codes.

        When ``card_id`` is provided, only ACCOUNT-level codes and CARD-level
        codes for that specific card apply. Function matrices are AND-merged
        across all active applicable codes so a lower-priority restriction is
        never dropped.
        """
        applied = self.active_codes(account_id)
        if card_id is not None:
            applied = [a for a in applied
                       if a.block_code_level == "ACCOUNT" or a.card_id == card_id]
        if not applied:
            return {"account_id": account_id, "applied": [], "effective": None,
                    "function_matrix": {}, "restricted_actions": []}

        definitions = {c.block_code_id: c for c in self.session.scalars(
            select(BlockCode).where(
                BlockCode.block_code_id.in_([a.block_code_id for a in applied])))}

        ordered = sorted(applied,
                         key=lambda a: (definitions[a.block_code_id].block_code_priority
                                        if a.block_code_id in definitions else 999))
        top = ordered[0]
        top_def = definitions.get(top.block_code_id)

        # AND-merge all active codes' matrices so any False restricts the action
        matrix: dict[str, bool] = {}
        denied_by_map: dict[str, str] = {}
        for a in ordered:
            defn = definitions.get(a.block_code_id)
            if not defn:
                continue
            for action, allowed in (defn.block_code_function_matrix or {}).items():
                if action not in matrix:
                    matrix[action] = bool(allowed)
                else:
                    matrix[action] = matrix[action] and bool(allowed)
                if not allowed and action not in denied_by_map:
                    denied_by_map[action] = defn.block_code_alias_name
        restricted = sorted(k for k, allowed in matrix.items() if not allowed)

        return {
            "account_id": account_id,
            "applied": [
                {
                    "applied_block_code_id": a.applied_block_code_id,
                    "alias": definitions[a.block_code_id].block_code_alias_name
                    if a.block_code_id in definitions else None,
                    "category": definitions[a.block_code_id].block_code_category
                    if a.block_code_id in definitions else None,
                    "level": a.block_code_level,
                    "card_id": a.card_id,
                    "type": definitions[a.block_code_id].block_code_type
                    if a.block_code_id in definitions else None,
                    "priority": definitions[a.block_code_id].block_code_priority
                    if a.block_code_id in definitions else None,
                    "entry_event": a.entry_event,
                    "entry_timestamp": a.entry_timestamp.isoformat() if a.entry_timestamp else None,
                    "applier": a.applier_user_id,
                }
                for a in ordered
            ],
            "effective": {
                "alias": top_def.block_code_alias_name if top_def else None,
                "description": top_def.block_code_description if top_def else None,
                "priority": top_def.block_code_priority if top_def else None,
            },
            "function_matrix": matrix,
            "restricted_actions": restricted,
            "denied_by_action": denied_by_map,
        }

    def check_action(self, account_id: str, action: str, *,
                     card_id: str | None = None) -> dict:
        state = self.effective(account_id, card_id=card_id)
        if not state["function_matrix"]:
            return {"allowed": True, "action": action, "denied_by": None}
        allowed = state["function_matrix"].get(action)
        if allowed is False:
            denier = (state.get("denied_by_action", {}).get(action)
                      or (state["effective"]["alias"] if state["effective"] else None))
            return {"allowed": False, "action": action,
                    "denied_by": denier,
                    "reason": f"restricted by {denier}"}
        return {"allowed": True, "action": action, "denied_by": None}

    # ---- apply / remove --------------------------------------------------
    def apply(self, *, account_id: str, alias: str, reason: str, actor: str,
              level: str | None = None, card_id: str | None = None,
              event: str = "BACKOFFICE", allow_permanent: bool = False
              ) -> AppliedBlockCode:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        code = self.definition(account.program_id, alias)

        if code.block_code_status != "ACTIVE":
            raise Conflict("block code is retired", code="BLOCK_CODE_INACTIVE",
                           details={"alias": alias})
        if code.block_code_type == "PERMANENT" and not allow_permanent:
            raise PolicyDenied(
                "a permanent block code requires an elevated authorisation",
                code="PERMANENT_BLOCK_FORBIDDEN",
                details={"alias": alias, "type": code.block_code_type})

        resolved_level = level or code.block_code_level
        if resolved_level != code.block_code_level:
            raise Conflict("block code level does not match its definition",
                           code="BLOCK_CODE_LEVEL_MISMATCH",
                           details={"alias": alias,
                                    "defined_level": code.block_code_level,
                                    "requested_level": resolved_level})
        if resolved_level == "CARD":
            if not card_id:
                raise Conflict("card_id is required for a card-level block",
                               code="CARD_ID_REQUIRED")
            card = self.session.get(Card, card_id)
            if not card or card.account_id != account_id:
                raise NotFound("card not found on this account",
                               details={"card_id": card_id})

        existing = self.session.scalar(
            select(AppliedBlockCode).where(
                AppliedBlockCode.account_id == account_id,
                AppliedBlockCode.block_code_id == code.block_code_id,
                AppliedBlockCode.card_id == (card_id if resolved_level == "CARD" else None),
                AppliedBlockCode.status == "ACTIVE"))
        if existing:
            raise Conflict("block code already active",
                           code="BLOCK_CODE_ALREADY_APPLIED",
                           details={"applied_block_code_id": existing.applied_block_code_id,
                                    "alias": alias})

        applied = AppliedBlockCode(
            applied_block_code_id=new("block_applied"),
            block_code_id=code.block_code_id,
            account_id=account_id,
            card_id=card_id if resolved_level == "CARD" else None,
            block_code_level=resolved_level,
            status="ACTIVE",
            entry_event=event,
            entry_timestamp=datetime.now(timezone.utc),
            applier_user_id=actor,
            reason=reason,
        )
        self.session.add(applied)

        if resolved_level == "CARD" and card_id:
            card = self.session.get(Card, card_id)
            card.card_status = ("PERM_BLOCKED" if code.block_code_type == "PERMANENT"
                                else "TEMP_BLOCKED")
        elif code.block_code_category == "CLOSURE":
            account.account_lifecycle = "CLOSED"
        elif code.block_code_category == "PORTFOLIO":
            account.account_lifecycle = "WRITE_OFF"

        self.session.add(BlockCodeAudit(
            block_code_audit_id=new("block_applied"),
            applied_block_code_id=applied.applied_block_code_id,
            block_code_id=code.block_code_id,
            account_id=account_id,
            card_id=card_id,
            action="APPLIED",
            event=event,
            actor=actor,
            reason=reason,
        ))
        from cms.services.events import EventService
        EventService(self.session).emit(
            "blockcode.applied",
            dedupe_key=f"blockcode.applied:{applied.applied_block_code_id}",
            account_id=account_id,
            payload={"applied_block_code_id": applied.applied_block_code_id,
                     "alias": code.block_code_alias_name,
                     "level": resolved_level, "card_id": card_id,
                     "type": code.block_code_type, "actor": actor})
        self.session.flush()
        return applied

    def remove(self, applied_id: str, *, reason: str, actor: str,
               event: str = "BACKOFFICE") -> AppliedBlockCode:
        applied = self.session.get(AppliedBlockCode, applied_id)
        if not applied:
            raise NotFound("applied block code not found",
                           details={"applied_block_code_id": applied_id})
        if applied.status != "ACTIVE":
            raise Conflict("block code is not active", code="BLOCK_CODE_NOT_ACTIVE")

        code = self.session.get(BlockCode, applied.block_code_id)
        if code and code.block_code_type == "PERMANENT":
            raise PolicyDenied(
                "a permanent block code cannot be removed",
                code="PERMANENT_BLOCK_IRREVOCABLE",
                details={"alias": code.block_code_alias_name,
                         "applied_block_code_id": applied_id})

        applied.status = "REMOVED"
        applied.exit_event = event
        applied.exit_timestamp = datetime.now(timezone.utc)
        applied.remover_user_id = actor
        applied.removal_reason = reason

        if applied.block_code_level == "CARD" and applied.card_id:
            self.session.flush()
            remaining = [a for a in self.active_codes(applied.account_id)
                         if a.card_id == applied.card_id
                         and a.applied_block_code_id != applied.applied_block_code_id]
            if not remaining:
                card = self.session.get(Card, applied.card_id)
                if card and card.card_status in ("TEMP_BLOCKED", "CRM_TEMP_BLOCKED"):
                    card.card_status = "ACTIVATED"

        self.session.add(BlockCodeAudit(
            block_code_audit_id=new("block_applied"),
            applied_block_code_id=applied.applied_block_code_id,
            block_code_id=applied.block_code_id,
            account_id=applied.account_id,
            card_id=applied.card_id,
            action="REMOVED",
            event=event,
            actor=actor,
            reason=reason,
        ))
        self.session.flush()
        return applied

    # ---- history ---------------------------------------------------------
    def history(self, account_id: str, *, limit: int = 100) -> list[BlockCodeAudit]:
        return list(self.session.scalars(
            select(BlockCodeAudit).where(BlockCodeAudit.account_id == account_id)
            .order_by(BlockCodeAudit.occurred_at.desc()).limit(limit)))
