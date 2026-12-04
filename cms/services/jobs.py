"""End-of-day and start-of-day batch.

The schedule is data, not code: ``job_sequence`` holds the ordered list per day
type, and each ``job_definition`` pins a job to a phase.

Execution rules enforced here:

* End-of-day jobs run at 23:59:59 of the business date, in sequence.
* Start-of-day jobs are refused until every end-of-day job has completed, and are
  attributed to the next calendar day.
* A day run is unique per business date. Re-running end of day after it completed
  is a conflict, not a second batch.
* A failing job stops the run: later jobs in the sequence do not execute.
"""
from __future__ import annotations

import logging

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

logger = logging.getLogger(__name__)
from sqlalchemy.orm import Session

from cms.core.config import settings
from cms.core.errors import Conflict, NotFound
from cms.core.ids import new
from cms.domain import jobs as catalog
from cms.domain.enums import JobPhase
from cms.models import (Account, BalanceSnapshot, Bill, DayRun, FinancialCharge,
                        JobDefinition, JobRun, JobSequence, LatePaymentCharge,
                        Program)
from cms.services.billing import BillingService
from cms.services.delinquency import DelinquencyService
from cms.services.fees import FeeService
from cms.services.ledger import LedgerService

INSTITUTION_TZ = ZoneInfo(settings.timezone)
HISTORY_STATUSES = ("ACTIVE", "DELINQUENT", "NPA")


def _local_stamp(day: date, at: time) -> datetime:
    return datetime.combine(day, at, tzinfo=INSTITUTION_TZ).astimezone(timezone.utc)


def ensure_catalog(session: Session) -> None:
    """Seed the job definitions and the four day-type lists. Idempotent."""
    existing = {row.job_code for row in session.scalars(select(JobDefinition))}
    for definition in catalog.JOB_DEFINITIONS:
        if definition.code not in existing:
            session.add(JobDefinition(
                job_code=definition.code, job_name=definition.name,
                job_phase=definition.phase, description=definition.description))
    session.flush()

    existing = {(row.day_type, row.job_code) for row in session.scalars(select(JobSequence))}
    for day_type, entries in catalog.SCHEDULE.items():
        for sequence_no, job_code in entries:
            if (day_type, job_code) in existing:
                continue
            session.add(JobSequence(
                sequence_id=new("sequence"), day_type=day_type,
                job_phase=catalog.BY_CODE[job_code].phase, job_code=job_code,
                sequence_no=sequence_no))
    session.flush()


class JobService:
    def __init__(self, session: Session):
        self.session = session
        self.ledger = LedgerService(session)
        self.fees = FeeService(session)
        self.billing = BillingService(session)
        self.delinquency = DelinquencyService(session)

    # -- schedule ----------------------------------------------------------
    def schedule(self, day_type: str) -> list[dict]:
        rows = self.session.execute(
            select(JobSequence, JobDefinition)
            .join(JobDefinition, JobDefinition.job_code == JobSequence.job_code)
            .where(JobSequence.day_type == day_type)
            .order_by(JobSequence.sequence_no)).all()
        return [{"sequence_no": seq.sequence_no, "job_code": seq.job_code,
                 "job_name": job.job_name, "phase": job.job_phase,
                 "description": job.description} for seq, job in rows]

    def full_schedule(self) -> list[dict]:
        return [{"day_type": day_type, "jobs": self.schedule(day_type)}
                for day_type in catalog.SCHEDULE]

    # -- day run -----------------------------------------------------------
    def get(self, day_run_id: str) -> DayRun:
        run = self.session.get(DayRun, day_run_id)
        if not run:
            raise NotFound("day run not found", details={"day_run_id": day_run_id})
        return run

    def for_date(self, business_date: date, *, simulation_id: str = "") -> DayRun | None:
        return self.session.scalar(
            select(DayRun).where(DayRun.business_date == business_date,
                                 DayRun.simulation_id == simulation_id))

    def _ensure_run(self, business_date: date, day_type: str | None,
                    actor: str | None, evidence: dict | None, *,
                    simulation_id: str = "",
                    account_ids: list[str] | None = None) -> DayRun:
        run = self.for_date(business_date, simulation_id=simulation_id)
        if run:
            return run
        if day_type is None:
            from cms.services.daytypes import DayTypeService

            resolved, detected = DayTypeService(self.session).resolve(
                business_date, account_ids=account_ids)
            day_type = resolved
            evidence = {"resolved": resolved, **(evidence or detected)}
        run = DayRun(day_run_id=new("day_run"), business_date=business_date,
                     simulation_id=simulation_id,
                     day_type=day_type, day_type_reason=evidence,
                     day_run_status="EOD_PENDING", triggered_by=actor)
        self.session.add(run)
        self.session.flush()
        return run

    def run_eod(self, business_date: date, *, day_type: str | None = None,
                actor: str | None = "scheduler",
                evidence: dict | None = None,
                simulation_id: str = "",
                account_ids: list[str] | None = None) -> DayRun:
        self._scoped_account_ids = account_ids
        run = self._ensure_run(business_date, day_type, actor, evidence,
                               simulation_id=simulation_id, account_ids=account_ids)
        if run.day_run_status in ("EOD_COMPLETED", "SOD_RUNNING", "COMPLETED"):
            raise Conflict("end of day already completed for this date",
                           code="EOD_ALREADY_COMPLETE",
                           details={"business_date": business_date.isoformat(),
                                    "day_run_id": run.day_run_id,
                                    "status": run.day_run_status})

        run.day_run_status = "EOD_RUNNING"
        run.eod_started_at = datetime.now(timezone.utc)
        self.session.flush()

        from cms.core import clock
        with clock.at(business_date):
            failed = self._execute(run, JobPhase.END_OF_DAY.value, business_date)
        if failed:
            run.day_run_status = "FAILED"
            self.session.flush()
            return run

        run.day_run_status = "EOD_COMPLETED"
        run.eod_completed_at = datetime.now(timezone.utc)
        self.session.flush()
        return run

    def run_sod(self, business_date: date, *, actor: str | None = "scheduler",
                simulation_id: str = "",
                account_ids: list[str] | None = None) -> DayRun:
        self._scoped_account_ids = account_ids
        run = self.for_date(business_date, simulation_id=simulation_id)
        if not run:
            raise Conflict("no end-of-day run exists for this date",
                           code="EOD_NOT_RUN",
                           details={"business_date": business_date.isoformat()})
        if run.day_run_status in ("EOD_PENDING", "EOD_RUNNING"):
            raise Conflict("start of day cannot run before end of day completes",
                           code="SOD_BEFORE_EOD",
                           details={"business_date": business_date.isoformat(),
                                    "status": run.day_run_status})
        if run.day_run_status in ("COMPLETED", "SOD_RUNNING"):
            raise Conflict("start of day already completed for this date",
                           code="SOD_ALREADY_COMPLETE",
                           details={"day_run_id": run.day_run_id,
                                    "status": run.day_run_status})
        if run.day_run_status == "FAILED":
            raise Conflict("the end-of-day run failed; start of day is blocked",
                           code="SOD_BLOCKED_BY_FAILURE",
                           details={"day_run_id": run.day_run_id})

        run.day_run_status = "SOD_RUNNING"
        run.sod_started_at = datetime.now(timezone.utc)
        self.session.flush()

        from cms.core import clock
        sod_date = business_date + timedelta(days=1)
        with clock.at(sod_date):
            failed = self._execute(run, JobPhase.START_OF_DAY.value, sod_date)
        if failed:
            run.day_run_status = "FAILED"
            self.session.flush()
            return run

        run.day_run_status = "COMPLETED"
        run.sod_completed_at = datetime.now(timezone.utc)
        self.session.flush()
        return run

    def run_day(self, business_date: date, *, day_type: str | None = None,
                actor: str | None = "scheduler",
                simulation_id: str = "",
                account_ids: list[str] | None = None) -> DayRun:
        run = self.run_eod(business_date, day_type=day_type, actor=actor,
                           simulation_id=simulation_id, account_ids=account_ids)
        if run.day_run_status != "EOD_COMPLETED":
            return run
        return self.run_sod(business_date, actor=actor,
                            simulation_id=simulation_id, account_ids=account_ids)

    # -- execution ---------------------------------------------------------
    def _execute(self, run: DayRun, phase: str, as_of: date) -> JobRun | None:
        handlers = {
            catalog.SNAPSHOT: self._snapshot,
            catalog.FC_ACCRUAL: self._accrue_finance_charge,
            catalog.FC_LIQUIDATION: self._liquidate_finance_charge,
            catalog.BILL_GENERATION: self._generate_bills,
            catalog.DPD_COUNTER: self._update_dpd,
            catalog.DPD_BUCKET: self._update_buckets,
            catalog.LPC_ACCRUAL: self._accrue_late_payment,
            catalog.LPC_LIQUIDATION: self._liquidate_late_payment,
            catalog.SURPLUS_SCAN: self._scan_surplus_refunds,
        }
        for entry in self.schedule(run.day_type):
            if entry["phase"] != phase:
                continue
            job_run = JobRun(
                job_run_id=new("job_run"), day_run_id=run.day_run_id,
                job_code=entry["job_code"], job_phase=entry["phase"],
                sequence_no=entry["sequence_no"], job_run_status="RUNNING",
                started_at=datetime.now(timezone.utc))
            self.session.add(job_run)
            self.session.flush()
            try:
                result = handlers[entry["job_code"]](as_of)
                job_run.result = result
                job_run.job_run_status = "COMPLETED"
            except Exception as exc:  # a failed job stops the batch
                job_run.job_run_status = "FAILED"
                job_run.error = f"{type(exc).__name__}: {exc}"[:240]
                job_run.finished_at = datetime.now(timezone.utc)
                self.session.flush()
                return job_run
            job_run.finished_at = datetime.now(timezone.utc)
            self.session.flush()
        return None

    # -- job implementations ----------------------------------------------
    def _accounts(self, statuses: tuple[str, ...] = HISTORY_STATUSES) -> list[Account]:
        stmt = select(Account).where(Account.account_lifecycle.in_(statuses))
        scoped = getattr(self, "_scoped_account_ids", None)
        if scoped is not None:
            stmt = stmt.where(Account.account_id.in_(scoped))
        return list(self.session.scalars(stmt))

    def _snapshot(self, as_of: date) -> dict:
        from cms.services.authorisations import AuthorisationService
        from cms.services.loans import LoanService

        # Expire stale authorisations and post any scheduled EMI instalments due today
        expired_auths = AuthorisationService(self.session).expire_stale()
        posted_emis = LoanService(self.session).post_due_installments(as_of)

        created = 0
        for account in self._accounts():
            existing = self.session.scalar(
                select(BalanceSnapshot).where(
                    BalanceSnapshot.account_id == account.account_id,
                    BalanceSnapshot.business_date == as_of))
            if existing:
                continue
            balance = self.ledger.balance(account.account_id)
            books = {b["ledger_code"]: b["balance_paise"]
                     for b in self.ledger.books(account.account_id) if b["entry_count"]}
            self.session.add(BalanceSnapshot(
                snapshot_id=new("snapshot"), account_id=account.account_id,
                business_date=as_of,
                total_outstanding_paise=balance.total_outstanding_paise,
                billed_outstanding_paise=balance.billed_outstanding_paise,
                unbilled_outstanding_paise=balance.unbilled_outstanding_paise,
                surplus_paise=balance.surplus_paise,
                authorised_paise=balance.authorised_paise, books=books))
            created += 1
        self.session.flush()
        return {"business_date": as_of.isoformat(), "accounts": len(self._accounts()),
                "snapshots_created": created, "expired_authorisations": expired_auths,
                "posted_emi_installments": posted_emis}

    def _scan_surplus_refunds(self, as_of: date) -> dict:
        from cms.services.campaigns import CampaignService

        tasks = CampaignService(self.session).run_surplus_refund_campaign(
            as_of=as_of, account_ids=getattr(self, "_scoped_account_ids", None))
        return {"business_date": as_of.isoformat(), "calls_queued": len(tasks),
                "surplus_paise": sum(t.amount_due_paise for t in tasks),
                "accounts": [t.account_id for t in tasks]}

    def _accrue_finance_charge(self, as_of: date) -> dict:
        from cms.services.blockcodes import BlockCodeService

        accrued = 0
        total = 0
        bc = BlockCodeService(self.session)
        # NPA accounts do not accrue standard income (non-accrual / interest suspense).
        for account in self._accounts(statuses=("ACTIVE", "DELINQUENT")):
            if not bc.check_action(account.account_id, "INTEREST_ACCRUAL")["allowed"]:
                continue
            # PRINCIPAL now holds retail purchases only; add CASH_PRINCIPAL.
            principal_only = max(0, self.ledger.code_balance(account.account_id, "PRINCIPAL"))
            cash_bal = max(0, self.ledger.code_balance(account.account_id, "CASH_PRINCIPAL"))
            basis = principal_only + cash_bal
            if basis <= 0:
                continue
            try:
                policy = self.fees.fee_policy(account.program_id, "FINANCIAL_CHARGE")
            except NotFound:
                # No finance-charge policy on this program: nothing to accrue.
                logger.debug("no FINANCIAL_CHARGE policy for %s", account.program_id)
                continue
            rate = int(policy.rules.get("percentage_bp") or policy.rules.get("apr_bp") or 0)
            amount = basis * rate // (10_000 * 365)
            if amount <= 0:
                continue
            existing = self.session.scalar(
                select(FinancialCharge).where(
                    FinancialCharge.account_id == account.account_id,
                    FinancialCharge.accrual_date == as_of))
            if existing:
                if existing.charge_state == "LIQUIDATED":
                    continue
                existing.basis_paise = basis
                existing.rate_bp = rate
                existing.amount_paise = amount
                continue
            self.session.add(FinancialCharge(
                financial_charge_id=new("finance_charge"),
                account_id=account.account_id, accrual_date=as_of,
                basis_paise=basis, rate_bp=rate, amount_paise=amount,
                charge_state="ACCRUED"))
            accrued += 1
            total += amount
        self.session.flush()
        return {"business_date": as_of.isoformat(), "accounts_accrued": accrued,
                "accrued_paise": total, "basis": "PRINCIPAL + CASH_PRINCIPAL (excl. fees/GST)"}

    def _liquidate_finance_charge(self, as_of: date) -> dict:
        from cms.services.cycles import CycleService

        stmt = select(FinancialCharge).where(
            FinancialCharge.charge_state == "ACCRUED",
            FinancialCharge.accrual_date <= as_of)
        scoped = getattr(self, "_scoped_account_ids", None)
        if scoped is not None:
            stmt = stmt.where(FinancialCharge.account_id.in_(scoped))
        rows = list(self.session.scalars(stmt))
        by_account: dict[str, list[FinancialCharge]] = {}
        for row in rows:
            by_account.setdefault(row.account_id, []).append(row)

        liquidated = 0
        total = 0
        cycles = CycleService(self.session)
        for account_id, entries in by_account.items():
            account = self.session.get(Account, account_id)
            if not account:
                continue
            # Only liquidate accounts whose billing cycle actually ends today.
            try:
                cycle = cycles.current(account, on=as_of)
                if cycle.period_end != as_of:
                    continue
            except Conflict:
                logger.debug("no open billing cycle for %s on %s",
                             account.account_id, as_of)
                continue
            amount = sum(e.amount_paise for e in entries)
            if amount <= 0:
                continue
            charge = self.fees.charge_amount(
                account_id, fee_code="FINANCIAL_CHARGE", fee_amount_paise=amount,
                base_amount_paise=sum(e.basis_paise for e in entries),
                reference=f"FC accrual to {as_of.isoformat()}",
                narrative=f"financial charge liquidation {as_of.isoformat()}")
            for entry in entries:
                entry.charge_state = "LIQUIDATED"
                entry.liquidated_on = as_of
                entry.voucher_id = charge.voucher_id
                entry.fee_charge_id = charge.fee_charge_id
            liquidated += 1
            total += amount
        self.session.flush()
        return {"business_date": as_of.isoformat(), "accounts_liquidated": liquidated,
                "liquidated_paise": total}

    def _generate_bills(self, as_of: date) -> dict:
        billed, skipped, failed = [], [], []
        for account in self._accounts():
            try:
                from cms.services.cycles import CycleService

                cycle = CycleService(self.session).current(account, on=as_of)
                if cycle.period_end != as_of:
                    continue
                self.billing.run_statement(account.account_id, as_of=as_of)
                billed.append(account.account_id)
            except Conflict as exc:
                if exc.code == "NOTHING_TO_BILL":
                    skipped.append(account.account_id)
                else:
                    failed.append({"account_id": account.account_id,
                                   "code": exc.code, "message": exc.message})
            except Exception as exc:
                failed.append({"account_id": account.account_id,
                               "code": type(exc).__name__, "message": str(exc)[:120]})
        self.session.flush()
        return {"business_date": as_of.isoformat(), "billed": len(billed),
                "skipped": len(skipped), "failed": failed,
                "billed_accounts": billed[:20]}

    def _update_dpd(self, as_of: date) -> dict:
        marked = self.billing.mark_overdue(as_of)
        counted, delinquent = 0, 0
        for account in self._accounts():
            record = self.delinquency.update_dpd(account.account_id, as_of=as_of)
            counted += 1
            if record.dpd > 0:
                delinquent += 1
        self.session.flush()
        return {"as_of": as_of.isoformat(), "accounts_counted": counted,
                "delinquent": delinquent, "bills_marked_overdue": marked}

    def _update_buckets(self, as_of: date) -> dict:
        updated, moved = 0, 0
        for account in self._accounts():
            record = self.delinquency.get(account.account_id)
            if not record:
                continue
            before = record.bucket
            after = self.delinquency.update_buckets(account.account_id)
            updated += 1
            if before != after.bucket:
                moved += 1
        self.session.flush()
        return {"as_of": as_of.isoformat(), "accounts_updated": updated,
                "bucket_moves": moved}

    def _accrue_late_payment(self, as_of: date) -> dict:
        from cms.services import breakdown
        from cms.services.blockcodes import BlockCodeService

        stmt = select(Bill).where(Bill.bill_status.in_(
            ["UNPAID", "MINIMUM_PAID", "OVERDUE", "OVERDUE_MINIMUM_PAID",
             "CARRY_FORWARD", "GENERATED", "PARTIALLY_PAID"]))
        scoped = getattr(self, "_scoped_account_ids", None)
        if scoped is not None:
            stmt = stmt.where(Bill.account_id.in_(scoped))
        unpaid = [b for b in self.session.scalars(stmt)
                  if b.payment_due_date < as_of
                  and b.amount_paid_paise < b.minimum_amount_due_paise
                  and sum(breakdown.bill_breakdown(self.session, b).values()) > 0]
        accrued, total = 0, 0
        bc = BlockCodeService(self.session)
        for bill in unpaid:
            existing = self.session.scalar(
                select(LatePaymentCharge).where(LatePaymentCharge.bill_id == bill.bill_id))
            if existing:
                continue
            account = self.session.get(Account, bill.account_id)
            if not bc.check_action(account.account_id, "LATE_PAYMENT_CHARGE")["allowed"]:
                continue
            try:
                policy = self.fees.fee_policy(account.program_id, "LATE_PAYMENT_CHARGE")
            except NotFound:
                logger.debug("no LATE_PAYMENT_CHARGE policy for %s",
                             account.program_id)
                continue
            outstanding = sum(breakdown.bill_breakdown(self.session, bill).values())
            amount = self.fees.compute(policy, outstanding)
            if amount <= 0:
                continue
            program = self.session.get(Program, account.program_id)
            from cms.core.money import bp as apply_bp

            gst = apply_bp(amount, int(policy.rules.get("gst_bp", program.gst_bp)))
            self.session.add(LatePaymentCharge(
                late_payment_charge_id=new("late_charge"), bill_id=bill.bill_id,
                account_id=bill.account_id, accrual_date=as_of,
                basis_paise=outstanding, amount_paise=amount, gst_paise=gst,
                charge_state="ACCRUED"))
            accrued += 1
            total += amount
        self.session.flush()
        return {"as_of": as_of.isoformat(), "bills_accrued": accrued,
                "accrued_paise": total}

    def _liquidate_late_payment(self, as_of: date) -> dict:
        from cms.services import breakdown

        stmt = select(LatePaymentCharge).where(
            LatePaymentCharge.charge_state == "ACCRUED")
        scoped = getattr(self, "_scoped_account_ids", None)
        if scoped is not None:
            stmt = stmt.where(LatePaymentCharge.account_id.in_(scoped))
        rows = list(self.session.scalars(stmt))
        grace = {p.program_id: p.grace_days
                 for p in self.session.scalars(select(Program))}
        liquidated, total = 0, 0
        for row in rows:
            bill = self.session.get(Bill, row.bill_id)
            if not bill:
                continue
            real_due = bill.payment_due_date + timedelta(
                days=grace.get(bill.program_id, 0))
            if real_due > as_of:
                continue
            unpaid = sum(breakdown.bill_breakdown(self.session, bill).values())
            if unpaid <= 0 or bill.amount_paid_paise >= bill.minimum_amount_due_paise:
                row.charge_state = "WAIVED"
                continue
            charge = self.fees.charge_amount(
                row.account_id, fee_code="LATE_PAYMENT_CHARGE",
                fee_amount_paise=row.amount_paise, base_amount_paise=row.basis_paise,
                reference=bill.bill_id,
                narrative=f"late payment charge for bill {bill.bill_number}")
            row.charge_state = "LIQUIDATED"
            row.liquidated_on = as_of
            row.voucher_id = charge.voucher_id
            row.fee_charge_id = charge.fee_charge_id
            liquidated += 1
            total += row.amount_paise
        self.session.flush()
        return {"as_of": as_of.isoformat(), "charges_liquidated": liquidated,
                "liquidated_paise": total}

    # -- views -------------------------------------------------------------
    def runs(self, day_run_id: str) -> list[JobRun]:
        return list(self.session.scalars(
            select(JobRun).where(JobRun.day_run_id == day_run_id)
            .order_by(JobRun.sequence_no)))
