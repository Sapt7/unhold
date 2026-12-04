"""Catalog operations for clients, products and programs.

Kept out of the routers so program creation stays one implementation, whether it
is called by an API client, the seed script or a test.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from cms.core.errors import Conflict
from cms.core.ids import new
from cms.models import Program


class CatalogService:
    def __init__(self, session: Session):
        self.session = session

    def create_program(self, *, client_id: str, product_id: str, programme_code: str,
                       program_name: str,
                       interest_free_days: int = 20, grace_days: int = 3,
                       default_bill_type: str = "STANDARD_MAD_TAD",
                       gst_bp: int = 1800, status: str = "DRAFT",
                       created_by: str = "system") -> Program:
        existing = self.session.query(Program).filter(
            Program.client_id == client_id,
            Program.programme_code == programme_code).first()
        if existing:
            raise Conflict("programme code already used for this client",
                           code="DUPLICATE_PROGRAMME",
                           details={"program_id": existing.program_id})
        program = Program(
            program_id=new("program"), client_id=client_id, product_id=product_id,
            programme_code=programme_code, program_name=program_name,
            interest_free_days=interest_free_days, grace_days=grace_days,
            default_bill_type=default_bill_type, gst_bp=gst_bp, status=status,
            created_by=created_by,
            approved_by=created_by if status == "ACTIVE" else None)
        self.session.add(program)
        self.session.flush()
        return program
