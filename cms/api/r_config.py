from __future__ import annotations


from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.api import serializers as s
from cms.api.deps import actor, db
from cms.core.errors import Conflict, NotFound
from cms.core.ids import new
from cms.domain.enums import PolicyCategory
from cms.models import Client, Policy, Product, Program
from cms.schemas import ClientCreate, PolicyCreate, ProductCreate, ProgramCreate
from cms.services.catalog import CatalogService
from cms.services.policy import PolicyEngine, validate_rules

router = APIRouter(tags=["Configuration"])


# ---- clients --------------------------------------------------------------
@router.post("/clients", status_code=201, summary="Create a client (one bank)")
def create_client(payload: ClientCreate, session: Session = Depends(db)):
    client = Client(client_id=new("client"), client_code=payload.client_code,
                    client_name=payload.client_name, state_code=payload.state_code,
                    gst_mode=payload.gst_mode, status="ACTIVE")
    session.add(client)
    session.flush()
    return s.client(client)


@router.get("/clients", summary="List clients")
def list_clients(session: Session = Depends(db)):
    rows = list(session.scalars(select(Client).order_by(Client.client_name)))
    return {"items": [s.client(c) for c in rows], "count": len(rows)}


# ---- products -------------------------------------------------------------
@router.post("/products", status_code=201, summary="Create a product type")
def create_product(payload: ProductCreate, session: Session = Depends(db)):
    product = Product(product_id=new("product"), product_code=payload.product_code,
                      product_type=payload.product_type,
                      product_name=payload.product_name,
                      description=payload.description, status="ACTIVE")
    session.add(product)
    session.flush()
    return s.product(product)


@router.get("/products", summary="List products")
def list_products(session: Session = Depends(db)):
    rows = list(session.scalars(select(Product).order_by(Product.product_name)))
    return {"items": [s.product(p) for p in rows], "count": len(rows)}


# ---- programs -------------------------------------------------------------
@router.post("/programs", status_code=201, summary="Create a program (an issuance)")
def create_program(payload: ProgramCreate, session: Session = Depends(db)):
    if not session.get(Client, payload.client_id):
        raise NotFound("client not found", details={"client_id": payload.client_id})
    if not session.get(Product, payload.product_id):
        raise NotFound("product not found", details={"product_id": payload.product_id})
    program = CatalogService(session).create_program(
        client_id=payload.client_id, product_id=payload.product_id,
        programme_code=payload.programme_code, program_name=payload.program_name,
        interest_free_days=payload.interest_free_days,
        grace_days=payload.grace_days, default_bill_type=payload.default_bill_type,
        gst_bp=payload.gst_bp)
    return s.program(program)


@router.get("/programs", summary="List programs")
def list_programs(client_id: str | None = None, session: Session = Depends(db)):
    stmt = select(Program)
    if client_id:
        stmt = stmt.where(Program.client_id == client_id)
    rows = list(session.scalars(stmt.order_by(Program.program_name)))
    return {"items": [s.program(p) for p in rows], "count": len(rows)}


@router.get("/programs/{program_id}", summary="Program detail, with its policies")
def get_program(program_id: str, session: Session = Depends(db)):
    program = session.get(Program, program_id)
    if not program:
        raise NotFound("program not found", details={"program_id": program_id})
    engine = PolicyEngine(session)
    return {
        "program": s.program(program),
        "policies": {
            "fees": [s.policy(p) for p in engine.with_category(program_id, "FEE")],
            "waivers": [s.policy(p) for p in engine.with_category(program_id, "WAIVER")],
            "service_requests": [s.policy(p) for p in
                                 engine.with_category(program_id, "SERVICE_REQUEST")],
            "loan": [s.policy(p) for p in engine.with_category(program_id, "LOAN")],
            "foreclosure": [s.policy(p) for p in
                            engine.with_category(program_id, "FORECLOSURE")],
            "cancellation": [s.policy(p) for p in
                             engine.with_category(program_id, "CANCELLATION")],
        },
    }


# ---- policies -------------------------------------------------------------
@router.post("/programs/{program_id}/policies", status_code=201,
             summary="Attach a policy to a program (new version)")
def create_policy(program_id: str, payload: PolicyCreate, session: Session = Depends(db),
                  actor_name: str = Depends(actor)):
    program = session.get(Program, program_id)
    if not program:
        raise NotFound("program not found", details={"program_id": program_id})
    validate_rules(payload.policy_category, payload.rules)

    latest = session.scalar(
        select(Policy).where(Policy.program_id == program_id,
                             Policy.policy_code == payload.policy_code)
        .order_by(Policy.policy_version.desc()))
    version = (latest.policy_version + 1) if latest else 1

    policy = Policy(
        policy_id=new("policy"), program_id=program_id,
        policy_category=payload.policy_category, policy_code=payload.policy_code,
        policy_name=payload.policy_name, policy_version=version,
        policy_status="DRAFT", rules=payload.rules,
        effective_from=payload.effective_from, effective_to=payload.effective_to,
        description=payload.description, created_by=actor_name)
    session.add(policy)
    session.flush()
    from cms.services.ledger import record_operation
    record_operation(session, "POLICY_DRAFT", actor=actor_name, account_id=None,
                     payload={**payload.model_dump(mode="json"), "program_id": program_id},
                     result={"policy_id": policy.policy_id, "version": version})
    return s.policy(policy)


@router.get("/programs/{program_id}/policies", summary="List policies for a program")
def list_policies(program_id: str, category: str | None = None,
                  session: Session = Depends(db)):
    stmt = select(Policy).where(Policy.program_id == program_id)
    if category:
        stmt = stmt.where(Policy.policy_category == category)
    rows = list(session.scalars(stmt.order_by(Policy.policy_category,
                                              Policy.policy_code,
                                              Policy.policy_version.desc())))
    return {"items": [s.policy(p) for p in rows], "count": len(rows)}


@router.get("/programs/{program_id}/fees", summary="Fee policies attached to the program")
def list_fees(program_id: str, session: Session = Depends(db)):
    rows = PolicyEngine(session).with_category(program_id, "FEE")
    return {"items": [{
        "policy_id": p.policy_id, "fee_code": p.policy_code,
        "fee_name": p.policy_name, "fee_type": p.rules.get("fee_type"),
        "fee_method": p.rules.get("fee_method"),
        "fee_class": p.rules.get("fee_class"),
        "flat_amount_paise": p.rules.get("flat_amount_paise", 0),
        "percentage_bp": p.rules.get("percentage_bp", 0),
        "slabs": p.rules.get("slabs"),
        "gst_bp": p.rules.get("gst_bp"),
        "cap_paise": p.rules.get("cap_paise"),
        "floor_paise": p.rules.get("floor_paise"),
    } for p in rows], "count": len(rows)}


@router.post("/policies/{policy_id}/activate", summary="Activate a policy version")
def activate_policy(policy_id: str, session: Session = Depends(db),
                    actor_name: str = Depends(actor)):
    policy = session.get(Policy, policy_id)
    if not policy:
        raise NotFound("policy not found", details={"policy_id": policy_id})
    if policy.policy_status == "ACTIVE":
        raise Conflict("policy version is already active", code="ALREADY_ACTIVE")
    if policy.policy_status == "REJECTED":
        raise Conflict("a rejected version cannot be activated", code="POLICY_REJECTED")
    # Maker-checker: the operator who drafted a version cannot make it live.
    if policy.created_by and policy.created_by == actor_name:
        from cms.core.errors import PolicyDenied
        raise PolicyDenied(
            "maker-checker violation: the author of a policy version cannot activate it",
            code="MAKER_CHECKER_VIOLATION",
            details={"created_by": policy.created_by, "actor": actor_name})

    for other in session.scalars(
            select(Policy).where(Policy.program_id == policy.program_id,
                                 Policy.policy_code == policy.policy_code,
                                 Policy.policy_status == "ACTIVE")):
        other.policy_status = "SUPERSEDED"
        if other.effective_to is None:
            other.effective_to = policy.effective_from
    policy.policy_status = "ACTIVE"
    policy.approved_by = actor_name
    session.flush()
    from cms.services.ledger import record_operation
    record_operation(session, "POLICY_ACTIVATE", actor=actor_name, account_id=None,
                     payload={"policy_id": policy_id, "policy_code": policy.policy_code,
                              "program_id": policy.program_id},
                     result={"version": policy.policy_version, "status": "ACTIVE"})
    return s.policy(policy)


@router.get("/programs/{program_id}/permissible-policies",
            summary="Permissible service request policies attached to the program")
def list_permissible_policies(program_id: str, service_request_code: str | None = None,
                              session: Session = Depends(db)):
    if not session.get(Program, program_id):
        raise NotFound("program not found", details={"program_id": program_id})
    rows = PolicyEngine(session).with_category(program_id, PolicyCategory.SERVICE_REQUEST.value)
    if service_request_code:
        target = service_request_code.upper()
        rows = [p for p in rows
                if str((p.rules or {}).get("service_request_code") or "").upper() == target]
    return {"items": [s.policy(p) for p in rows], "count": len(rows)}


@router.get("/programs/{program_id}/capabilities",
            summary="What this program can actually do, derived from its policies")
def capabilities(program_id: str, session: Session = Depends(db)):
    program = session.get(Program, program_id)
    if not program:
        raise NotFound("program not found", details={"program_id": program_id})
    engine = PolicyEngine(session)
    fee_codes = [p.policy_code for p in engine.with_category(program_id, "FEE")]
    return {
        "program_id": program_id,
        "fees": fee_codes,
        "waivers": [p.policy_code for p in engine.with_category(program_id, "WAIVER")],
        "can_lend": engine.loan_policy(program_id) is not None,
        "can_foreclose": engine.foreclosure_policy(program_id) is not None,
        "can_cancel": engine.cancellation_policy(program_id) is not None,
        "bill_policy": bool(engine.optional(program_id, "BILL_MINIMUM_DUE",
                                            category=PolicyCategory.BILL.value)),
    }
