from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.api import serializers as s
from cms.api.deps import actor, db, idempotency_key, run_operation
from cms.core.errors import NotFound
from cms.models import Account, BalanceSnapshot, DayRun, JobDefinition
from cms.schemas import DayRunRequest
from cms.services.daytypes import DayTypeService
from cms.services.jobs import JobService

router = APIRouter(prefix="/jobs", tags=["Batch - End of Day"])


@router.get("/definitions", summary="Job catalogue with phases")
def definitions(session: Session = Depends(db)):
    rows = list(session.scalars(select(JobDefinition).order_by(JobDefinition.job_phase,
                                                               JobDefinition.job_code)))
    return {"items": [{"job_code": j.job_code, "job_name": j.job_name,
                       "phase": j.job_phase, "description": j.description,
                       "enabled": j.enabled} for j in rows], "count": len(rows)}


@router.get("/schedule", summary="Ordered job list per day type")
def schedule(day_type: str | None = None, session: Session = Depends(db)):
    service = JobService(session)
    if day_type:
        return {"day_type": day_type, "jobs": service.schedule(day_type)}
    return {"day_types": service.full_schedule()}


@router.get("/day-type", summary="Which day type a date resolves to")
def day_type(business_date: date, session: Session = Depends(db)):
    resolved, evidence = DayTypeService(session).resolve(business_date)
    return {"business_date": business_date.isoformat(), "day_type": resolved,
            "evidence": evidence}


@router.post("/run-eod", status_code=201,
             summary="Run the end-of-day jobs for a business date")
def run_eod(payload: DayRunRequest, session: Session = Depends(db),
            actor_name: str = Depends(actor),
            key: str | None = Depends(idempotency_key)):
    def work(op):
        service = JobService(session)
        resolved, evidence = DayTypeService(session).resolve(payload.business_date)
        day_type = payload.day_type or resolved
        run = service.run_eod(payload.business_date, day_type=day_type,
                              actor=actor_name,
                              evidence={"resolved": resolved, **evidence})
        return {"day_run": s.day_run(run, service.runs(run.day_run_id)),
                "resolved_day_type": resolved}

    return run_operation(session, operation_type="JOB_EOD", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "phase": "EOD"},
                         actor_name=actor_name, account_id=None, fn=work)


@router.post("/run-sod", status_code=201,
             summary="Run the start-of-day jobs (requires end of day to be complete)")
def run_sod(payload: DayRunRequest, session: Session = Depends(db),
            actor_name: str = Depends(actor),
            key: str | None = Depends(idempotency_key)):
    def work(op):
        service = JobService(session)
        run = service.run_sod(payload.business_date, actor=actor_name)
        return {"day_run": s.day_run(run, service.runs(run.day_run_id))}

    return run_operation(session, operation_type="JOB_SOD", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "phase": "SOD"},
                         actor_name=actor_name, account_id=None, fn=work)


@router.post("/run-day", status_code=201,
             summary="Run end of day then start of day for a business date")
def run_day(payload: DayRunRequest, session: Session = Depends(db),
            actor_name: str = Depends(actor),
            key: str | None = Depends(idempotency_key)):
    def work(op):
        service = JobService(session)
        resolved, evidence = DayTypeService(session).resolve(payload.business_date)
        day_type = payload.day_type or resolved
        run = service.run_day(payload.business_date, day_type=day_type,
                              actor=actor_name)
        return {"day_run": s.day_run(run, service.runs(run.day_run_id)),
                "resolved_day_type": resolved}

    return run_operation(session, operation_type="JOB_DAY", key=key,
                         payload={**payload.model_dump(mode="json")},
                         actor_name=actor_name, account_id=None, fn=work)


@router.get("/day-runs", summary="Day run history")
def list_day_runs(limit: int = Query(default=30, le=200), session: Session = Depends(db)):
    rows = list(session.scalars(
        select(DayRun).order_by(DayRun.business_date.desc()).limit(limit)))
    service = JobService(session)
    return {"items": [s.day_run(r, service.runs(r.day_run_id)) for r in rows],
            "count": len(rows)}


@router.get("/day-runs/{day_run_id}", summary="One day run with every job")
def get_day_run(day_run_id: str, session: Session = Depends(db)):
    service = JobService(session)
    run = service.get(day_run_id)
    return s.day_run(run, service.runs(day_run_id))


@router.get("/accounts/{account_id}/snapshots", summary="End-of-day balance snapshots")
def snapshots(account_id: str, limit: int = Query(default=30, le=200),
              session: Session = Depends(db)):
    if not session.get(Account, account_id):
        raise NotFound("account not found", details={"account_id": account_id})
    rows = list(session.scalars(
        select(BalanceSnapshot).where(BalanceSnapshot.account_id == account_id)
        .order_by(BalanceSnapshot.business_date.desc()).limit(limit)))
    return {"items": [s.snapshot(r) for r in rows], "count": len(rows)}
