from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.api import serializers as s
from cms.api.deps import actor, db, idempotency_key, run_operation
from cms.schemas import (QueryAsk, ServiceRequestCreate2, ServiceRequestResolve,
                         TeamCreate, TeamMemberAdd, UserCreate)
from cms.services.queries import QueryService
from cms.services.service_requests import ServiceRequestService
from cms.services.teams import TeamService

router = APIRouter(tags=["Catalogue", "Teams", "Queries", "Service Requests"])


# ---- teams and users -------------------------------------------------------
@router.post("/teams", status_code=201, summary="Create a team")
def create_team(payload: TeamCreate, session: Session = Depends(db)):
    team = TeamService(session).create_team(
        client_id=payload.client_id, code=payload.team_code,
        name=payload.team_name, description=payload.description)
    return {"team_id": team.team_id, "team_code": team.team_code,
            "team_name": team.team_name}


@router.get("/teams", summary="Teams and their members")
def list_teams(client_id: str | None = None, session: Session = Depends(db)):
    from cms.models import Team

    stmt = select(Team)
    if client_id:
        stmt = stmt.where(Team.client_id == client_id)
    service = TeamService(session)
    rows = list(session.scalars(stmt.order_by(Team.team_code)))
    return {"items": [{"team_id": t.team_id, "team_code": t.team_code,
                       "team_name": t.team_name,
                       "members": [{"user_id": u.user_id, "user_code": u.user_code,
                                    "full_name": u.full_name}
                                   for u in service.members(t.team_id)]}
                      for t in rows], "count": len(rows)}


@router.post("/teams/{team_id}/members", status_code=201, summary="Add a team member")
def add_member(team_id: str, payload: TeamMemberAdd, session: Session = Depends(db)):
    membership = TeamService(session).add_member(team_id, payload.user_id,
                                                 payload.role_in_team)
    return {"membership_id": membership.membership_id, "team_id": team_id,
            "user_id": payload.user_id}


@router.post("/users", status_code=201, summary="Create a user")
def create_user(payload: UserCreate, session: Session = Depends(db)):
    user = TeamService(session).create_user(
        client_id=payload.client_id, code=payload.user_code,
        full_name=payload.full_name, email=payload.email, role=payload.role)
    return {"user_id": user.user_id, "user_code": user.user_code,
            "full_name": user.full_name}


# ---- catalogue -------------------------------------------------------------
@router.get("/catalogue", summary="Every query, request and complaint type")
def catalogue(category: str | None = None, session: Session = Depends(db)):
    entries = ServiceRequestService(session).catalogue()
    if category:
        entries = [e for e in entries if e["category"] == category]
    return {"items": entries, "count": len(entries)}


# ---- queries ---------------------------------------------------------------
@router.post("/accounts/{account_id}/queries", status_code=201,
             summary="Answer a query and log it as a service request")
def ask_query(account_id: str, payload: QueryAsk, session: Session = Depends(db),
              actor_name: str = Depends(actor),
              key: str | None = Depends(idempotency_key)):
    def work(op):
        return QueryService(session).answer(
            account_id, payload.query_code, params=payload.parameters,
            asked_by=actor_name)

    return run_operation(session, operation_type="QUERY", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)


# ---- catalogue-driven service requests ------------------------------------
@router.post("/accounts/{account_id}/service-requests", status_code=201,
             summary="Register a request or complaint from the catalogue")
def create_request(account_id: str, payload: ServiceRequestCreate2,
                   session: Session = Depends(db), actor_name: str = Depends(actor),
                   key: str | None = Depends(idempotency_key)):
    def work(op):
        request = ServiceRequestService(session).create(
            account_id=account_id, catalogue_code=payload.catalogue_code,
            actor=actor_name, subject=payload.subject,
            description=payload.description, priority=payload.priority,
            parameters=payload.parameters)
        return {"request": s.service_request(request)}

    return run_operation(session, operation_type="SR_CATALOGUE", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)


@router.post("/service-requests/{request_id}/resolve",
             summary="Approve or reject - only a member of the assigned team")
def resolve_request(request_id: str, payload: ServiceRequestResolve,
                    session: Session = Depends(db), actor_name: str = Depends(actor),
                    key: str | None = Depends(idempotency_key)):
    def work(op):
        user = TeamService(session).user_by_code(payload.user_code)
        request = ServiceRequestService(session).resolve(
            request_id, resolution=payload.resolution,
            actor_user_id=user.user_id if user else payload.user_code,
            reason=payload.reason)
        return {"request": s.service_request(request)}

    return run_operation(session, operation_type="SR_RESOLVE", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "request_id": request_id},
                         actor_name=actor_name, account_id=None, fn=work)
