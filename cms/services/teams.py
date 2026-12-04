"""Teams and the people in them.

Work is assigned to a team, never to a person: any member can open, approve or
reject it. Membership is the only access control the CRM needs, and it is checked
on every state change rather than trusted from the request.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import Conflict, NotFound
from cms.core.ids import new
from cms.models import Team, TeamMember, User


class TeamService:
    def __init__(self, session: Session):
        self.session = session

    def create_team(self, *, client_id: str, code: str, name: str,
                    description: str | None = None) -> Team:
        existing = self.session.scalar(
            select(Team).where(Team.client_id == client_id, Team.team_code == code))
        if existing:
            raise Conflict("team code already exists", code="DUPLICATE_TEAM",
                           details={"team_id": existing.team_id})
        team = Team(team_id=new("team"), client_id=client_id, team_code=code,
                    team_name=name, description=description, status="ACTIVE")
        self.session.add(team)
        self.session.flush()
        return team

    def create_user(self, *, client_id: str, code: str, full_name: str,
                    email: str | None = None, role: str = "AGENT") -> User:
        existing = self.session.scalar(
            select(User).where(User.client_id == client_id, User.user_code == code))
        if existing:
            raise Conflict("user code already exists", code="DUPLICATE_USER",
                           details={"user_id": existing.user_id})
        user = User(user_id=new("user"), client_id=client_id, user_code=code,
                    full_name=full_name, email=email, role=role, status="ACTIVE")
        self.session.add(user)
        self.session.flush()
        return user

    def add_member(self, team_id: str, user_id: str, role: str = "MEMBER") -> TeamMember:
        if not self.session.get(Team, team_id):
            raise NotFound("team not found", details={"team_id": team_id})
        if not self.session.get(User, user_id):
            raise NotFound("user not found", details={"user_id": user_id})
        existing = self.session.scalar(
            select(TeamMember).where(TeamMember.team_id == team_id,
                                     TeamMember.user_id == user_id))
        if existing:
            return existing
        membership = TeamMember(membership_id=new("membership"), team_id=team_id,
                                user_id=user_id, role_in_team=role)
        self.session.add(membership)
        self.session.flush()
        return membership

    def team_by_code(self, client_id: str, code: str) -> Team | None:
        return self.session.scalar(
            select(Team).where(Team.client_id == client_id, Team.team_code == code))

    def user_by_code(self, code: str, *, client_id: str | None = None) -> User | None:
        stmt = select(User).where(User.user_code == code)
        if client_id:
            stmt = stmt.where(User.client_id == client_id)
        return self.session.scalar(stmt)

    def members(self, team_id: str) -> list[User]:
        return list(self.session.scalars(
            select(User).join(TeamMember, TeamMember.user_id == User.user_id)
            .where(TeamMember.team_id == team_id)))

    def teams_for(self, user_id: str) -> list[Team]:
        return list(self.session.scalars(
            select(Team).join(TeamMember, TeamMember.team_id == Team.team_id)
            .where(TeamMember.user_id == user_id)))

    def can_act(self, user_id: str | None, team_id: str | None) -> bool:
        """Membership check: the only thing that authorises a team action."""
        if not user_id or not team_id:
            return False
        return self.session.scalar(
            select(TeamMember).where(TeamMember.team_id == team_id,
                                     TeamMember.user_id == user_id)) is not None
