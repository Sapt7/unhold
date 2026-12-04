from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.api import serializers as s
from cms.api.deps import actor, db, idempotency_key, run_operation
from cms.core.errors import NotFound
from cms.models import BillLine
from cms.schemas import RepaymentCreate, StatementRun
from cms.services.billing import BillingService

router = APIRouter(tags=["Bill Management"])


@router.post("/accounts/{account_id}/bills/run", status_code=201,
             summary="Generate a statement from unbilled receivable entries")
def run_statement(account_id: str, payload: StatementRun, session: Session = Depends(db),
                  actor_name: str = Depends(actor),
                  key: str | None = Depends(idempotency_key)):
    def work(op):
        bill = BillingService(session).run_statement(account_id, as_of=payload.as_of)
        return {"bill": s.bill(bill)}

    return run_operation(session, operation_type="STATEMENT_RUN", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)


@router.get("/accounts/{account_id}/bills", summary="Statement history")
def list_bills(account_id: str, limit: int = Query(default=24, le=100),
               session: Session = Depends(db)):
    bills = BillingService(session).list_bills(account_id, limit=limit)
    return {"items": [s.bill(b) for b in bills], "count": len(bills)}


@router.get("/accounts/{account_id}/bills/current", summary="Current statement")
def current_bill(account_id: str, session: Session = Depends(db)):
    bill = BillingService(session).current(account_id)
    if not bill:
        raise NotFound("no current statement", details={"account_id": account_id})
    return s.bill(bill)


@router.get("/bills/{bill_id}/statement.pdf", summary="The statement PDF for this bill",
            response_class=FileResponse)
def statement_pdf(bill_id: str, session: Session = Depends(db)):
    bill = BillingService(session).get(bill_id)
    if not bill.statement_pdf_path:
        from cms.core.errors import Conflict

        raise Conflict("statement PDF has not been generated for this bill",
                       code="STATEMENT_NOT_GENERATED")
    from pathlib import Path

    path = Path(bill.statement_pdf_path)
    if not path.exists():
        from cms.core.errors import NotFound as Missing

        raise Missing("statement file is missing", details={"bill_id": bill_id})
    return FileResponse(str(path), media_type="application/pdf",
                        filename=f"statement-{bill.bill_number}.pdf")


@router.get("/accounts/{account_id}/cycle-dates",
            summary="Available billing cycle dates for this account")
def cycle_dates(account_id: str, session: Session = Depends(db)):
    from cms.services.accounts import AccountService
    from cms.services.cycles import CycleService

    account = AccountService(session).get(account_id)
    service = CycleService(session)
    calendar = service.calendar(account)
    return {"account_id": account_id, "program_id": account.program_id,
            "next_cycle_date": service.next_date(account),
            "items": [{"date": c["date"].isoformat(), "status": c["status"]}
                      for c in calendar],
            "count": len(calendar)}


@router.get("/accounts/{account_id}/billing-cycles", summary="Billing cycles")
def billing_cycles(account_id: str, session: Session = Depends(db)):
    from cms.services.cycles import CycleService

    rows = CycleService(session).list(account_id)
    return {"items": [{"billing_cycle_id": c.billing_cycle_id,
                       "cycle_number": c.cycle_number,
                       "period_start": c.period_start.isoformat(),
                       "period_end": c.period_end.isoformat(),
                       "status": c.cycle_status,
                       "bill_id": c.bill_id} for c in rows],
            "count": len(rows)}


@router.get("/bills/{bill_id}", summary="Bill detail")
def get_bill(bill_id: str, session: Session = Depends(db)):
    return s.bill(BillingService(session).get(bill_id))


@router.get("/bills/{bill_id}/lines", summary="Statement lines")
def bill_lines(bill_id: str, session: Session = Depends(db)):
    lines = list(session.scalars(
        select(BillLine).where(BillLine.bill_id == bill_id)
        .order_by(BillLine.created_at)))
    return {"items": [{"bill_line_id": l.bill_line_id, "component": l.bill_component,
                       "description": l.description, "amount_paise": l.amount_paise,
                       "entry_id": l.entry_id} for l in lines], "count": len(lines)}


@router.post("/accounts/{account_id}/repayments", status_code=201,
             summary="Receive a repayment (credit balance), then allocate")
def receive_repayment(account_id: str, payload: RepaymentCreate,
                      session: Session = Depends(db), actor_name: str = Depends(actor),
                      key: str | None = Depends(idempotency_key)):
    def work(op):
        result = BillingService(session).receive_repayment(
            account_id, amount_paise=payload.amount_paise, channel=payload.channel,
            external_ref=payload.external_ref, operation_id=op.operation_id,
            allocate=payload.allocate)
        return {**result,
                "balance": BillingService(session).ledger.balance(account_id).to_dict()}

    return run_operation(session, operation_type="REPAYMENT", key=key,
                         payload={**payload.model_dump(mode="json"),
                                  "account_id": account_id},
                         actor_name=actor_name, account_id=account_id, fn=work)


@router.post("/accounts/{account_id}/allocations", status_code=201,
             summary="Allocate an existing credit balance to open bills")
def allocate(account_id: str, amount_paise: int, session: Session = Depends(db),
             key: str | None = Depends(idempotency_key)):
    from cms.services.accounts import AccountService

    def work(op):
        account = AccountService(session).get(account_id)
        return BillingService(session).allocate(account, amount_paise,
                                                operation_id=op.operation_id)

    return run_operation(session, operation_type="ALLOCATE", key=key,
                         payload={"account_id": account_id,
                                  "amount_paise": amount_paise},
                         actor_name="crm.agent", account_id=account_id, fn=work)


@router.get("/accounts/{account_id}/apportionments",
            summary="What each repayment paid off, line by line and debit transaction impact")
def apportionments(account_id: str, limit: int = Query(default=200, le=500),
                   session: Session = Depends(db)):
    from cms.models import Bill, LedgerEntry, LedgerVoucher
    from cms.services.apportionment import ApportionmentService

    rows = ApportionmentService(session).for_account(account_id, limit=limit)
    # Process chronologically so remaining balance on each debit entry is exact across multiple repayments
    chrono_rows = sorted(rows, key=lambda r: (r.applied_at, r.sequence_no))
    vouchers = {v.voucher_id: v for v in session.scalars(
        select(LedgerVoucher).where(LedgerVoucher.account_id == account_id))}
    bills = {b.bill_id: b for b in session.scalars(
        select(Bill).where(Bill.account_id == account_id))}
    debit_entries = list(session.scalars(
        select(LedgerEntry).where(
            LedgerEntry.account_id == account_id,
            LedgerEntry.entry_direction == "D",
            LedgerEntry.due_amount_paise > 0)
        .order_by(LedgerEntry.posted_at, LedgerEntry.entry_id)))
    remaining_by_entry: dict[str, int] = {
        e.entry_id: e.transaction_amount_paise for e in debit_entries
    }

    grouped: dict[str, dict] = {}
    for row in chrono_rows:
        v = vouchers.get(row.repayment_voucher_id)
        b = bills.get(row.bill_id) if row.bill_id else None
        bucket = grouped.setdefault(row.repayment_voucher_id, {
            "repayment_voucher_id": row.repayment_voucher_id,
            "voucher_number": v.voucher_number if v else None,
            "narrative": v.narrative if v else None,
            "applied_at": row.applied_at.isoformat() if row.applied_at else None,
            "strategy": row.strategy,
            "lines": [],
            "debit_impacts": [],
            "total_paise": 0,
        })
        line_dict = s.apportionment(row)
        line_dict["bill_reference"] = b.bill_reference if b else None
        bucket["lines"].append(line_dict)
        bucket["total_paise"] += row.amount_paise

        # Attribute this allocation line to matching debit transactions FIFO
        to_apply = row.amount_paise
        candidates = [
            e for e in debit_entries
            if remaining_by_entry.get(e.entry_id, 0) > 0
            and e.ledger_code == row.ledger_code
            and (not row.bill_id or e.bill_id == row.bill_id)
        ]
        if not candidates:
            candidates = [
                e for e in debit_entries
                if remaining_by_entry.get(e.entry_id, 0) > 0
                and e.ledger_code == row.ledger_code
            ]
        for entry in candidates:
            if to_apply <= 0:
                break
            avail = remaining_by_entry[entry.entry_id]
            take = min(avail, to_apply)
            remaining_by_entry[entry.entry_id] = avail - take
            to_apply -= take
            bucket["debit_impacts"].append({
                "entry_id": entry.entry_id,
                "transaction_number": entry.transaction_number,
                "value_date": entry.value_date.isoformat() if entry.value_date else None,
                "narrative": entry.narrative or entry.transaction_code,
                "ledger_code": entry.ledger_code,
                "component": row.component,
                "bill_id": row.bill_id,
                "bill_reference": b.bill_reference if b else entry.bill_number,
                "original_debit_paise": entry.transaction_amount_paise,
                "applied_paise": take,
                "remaining_after_paise": remaining_by_entry[entry.entry_id],
            })
        if to_apply > 0:
            bucket["debit_impacts"].append({
                "entry_id": None,
                "transaction_number": None,
                "value_date": None,
                "narrative": f"{row.component} ({row.ledger_code})",
                "ledger_code": row.ledger_code,
                "component": row.component,
                "bill_id": row.bill_id,
                "bill_reference": b.bill_reference if b else None,
                "original_debit_paise": to_apply,
                "applied_paise": to_apply,
                "remaining_after_paise": 0,
            })

    repayments_list = list(reversed(list(grouped.values())))
    return {"account_id": account_id, "repayments": repayments_list,
            "count": len(repayments_list)}


@router.get("/accounts/{account_id}/apportionment-policy",
            summary="Which apportionment strategy this program uses")
def apportionment_policy(account_id: str, session: Session = Depends(db)):
    from cms.services.accounts import AccountService
    from cms.services.apportionment import ApportionmentService

    account = AccountService(session).get(account_id)
    strategy, tiers = ApportionmentService(session).strategy(account)
    return {"account_id": account_id, "program_id": account.program_id,
            "strategy": strategy, "order": [list(t) for t in tiers]}


@router.get("/apportionments/{repayment_voucher_id}",
            summary="The apportionment of one repayment")
def repayment_apportionment(repayment_voucher_id: str, session: Session = Depends(db)):
    from cms.services.apportionment import ApportionmentService

    rows = ApportionmentService(session).by_repayment(repayment_voucher_id)
    if not rows:
        raise NotFound("no apportionment for that repayment",
                       details={"repayment_voucher_id": repayment_voucher_id})
    return {"repayment_voucher_id": repayment_voucher_id,
            "lines": [s.apportionment(r) for r in rows],
            "total_paise": sum(r.amount_paise for r in rows)}


@router.post("/bills/mark-overdue", summary="Age due bills (batch job)")
def mark_overdue(as_of: date | None = None, session: Session = Depends(db)):
    count = BillingService(session).mark_overdue(as_of or date.today())
    return {"bills_marked": count, "as_of": (as_of or date.today()).isoformat()}
