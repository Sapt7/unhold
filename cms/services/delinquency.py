"""Delinquency management.

DPD is derived from bill due dates and unpaid amounts; the bucket and the NPA
stage follow from DPD. Bucket transitions are audited because reaging is a
regulated event - it must be explainable months later.

Progressive restriction is driven by a *mapping policy* (DPD -> block code alias),
so a bank can change when an account becomes restricted without a release.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core import clock
from cms.core.errors import Conflict, NotFound
from cms.services import breakdown
from cms.core.ids import new
from cms.models import (Account, Bill, BucketBalance, BucketBalanceAudit,
                        Delinquency, OtsCase)
from cms.services.blockcodes import BlockCodeService
from cms.services.events import EventService
from cms.services.policy import PolicyEngine

BUCKETS = [
    (1, "BUCKET_1_29"),
    (30, "BUCKET_30_59"),
    (60, "BUCKET_60_89"),
    (90, "BUCKET_90_119"),
    (120, "BUCKET_120_149"),
    (150, "BUCKET_150_179"),
    (180, "BUCKET_180_209"),
    (210, "BUCKET_ABOVE_209"),
]


def bucket_for(dpd: int) -> str:
    if dpd <= 0:
        return "CURRENT"
    chosen = "BUCKET_1_29"
    for threshold, name in BUCKETS:
        if dpd >= threshold:
            chosen = name
    return chosen


class DelinquencyService:
    def __init__(self, session: Session):
        self.session = session
        self.policies = PolicyEngine(session)
        self.block_codes = BlockCodeService(session)

    def get(self, account_id: str) -> Delinquency | None:
        return self.session.scalar(
            select(Delinquency).where(Delinquency.account_id == account_id))

    # ---- ageing ----------------------------------------------------------
    def bill_breakdown(self, bill: Bill) -> dict[str, int]:
        """Delegates to the shared breakdown so delinquency and apportionment can
        never disagree about what a bill is made of."""
        return breakdown.bill_breakdown(self.session, bill)

    def overdue_by_bucket(self, account_id: str, as_of: date) -> dict[str, dict]:
        """Age each unpaid bill separately and aggregate into buckets.

        A bill that is 70 days past due sits in the 60-89 bucket even if another
        bill on the same account is only 10 days past due, so an account can hold
        balances in more than one bucket.
        """
        account = self.session.get(Account, account_id)
        bills = [b for b in self.session.scalars(
            select(Bill).where(Bill.account_id == account_id,
                               Bill.bill_status.in_(["UNPAID", "MINIMUM_PAID", "OVERDUE",
                                                     "OVERDUE_MINIMUM_PAID", "CARRY_FORWARD",
                                                     "GENERATED", "PARTIALLY_PAID"])))
            if sum(breakdown.bill_breakdown(self.session, b).values()) > 0]

        buckets: dict[str, dict] = {}
        for bill in bills:
            # Paying >= MAD on or before the due date keeps a revolving bill current (0 DPD).
            mad_met_on_time = (
                bill.minimum_amount_due_paise > 0
                and bill.amount_paid_paise >= bill.minimum_amount_due_paise
                and account is not None
                and account.last_payment_date is not None
                and account.last_payment_date <= bill.payment_due_date
            )
            if mad_met_on_time:
                continue
            components = breakdown.bill_breakdown(self.session, bill)
            total = sum(components.values())
            if total <= 0:
                continue
            age = max(0, (as_of - bill.payment_due_date).days)
            name = bucket_for(age)
            entry = buckets.setdefault(name, {
                "components": breakdown.empty_components(), "max_dpd": 0,
                "oldest_due_date": bill.payment_due_date, "bill_count": 0})
            for component, amount in components.items():
                entry["components"][component] += amount
            entry["max_dpd"] = max(entry["max_dpd"], age)
            entry["oldest_due_date"] = min(entry["oldest_due_date"],
                                           bill.payment_due_date)
            entry["bill_count"] += 1
        return buckets

    def update_dpd(self, account_id: str, *, as_of: date | None = None) -> Delinquency:
        """Counter job: DPD, the overdue amount and its component split."""
        as_of = as_of or clock.today()
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})

        by_bucket = self.overdue_by_bucket(account_id, as_of)
        totals = breakdown.empty_components()
        dpd = 0
        oldest = None
        for entry in by_bucket.values():
            for component, amount in entry["components"].items():
                totals[component] += amount
            dpd = max(dpd, entry["max_dpd"])
            oldest = entry["oldest_due_date"] if oldest is None else min(
                oldest, entry["oldest_due_date"])

        record = self.get(account_id)
        old_dpd = record.dpd if record else 0
        if not record:
            record = Delinquency(delinquency_id=new("delinquency"),
                                 account_id=account_id)
            self.session.add(record)

        record.dpd = dpd
        record.overdue_amount_paise = sum(totals.values())
        record.overdue_principal_paise = totals["principal"]
        record.overdue_cash_principal_paise = totals["cash_principal"]
        record.overdue_emi_principal_paise = totals["emi_principal"]
        record.overdue_emi_interest_paise = totals["emi_interest"]
        record.overdue_fee_paise = totals["fee"]
        record.overdue_charge_paise = totals["charge"]
        record.overdue_gst_paise = totals["gst"]
        record.oldest_due_date = oldest
        record.last_payment_date = account.last_payment_date
        record.last_payment_amount_paise = account.last_payment_paise
        record.delinquency_status = "DELINQUENT" if dpd > 0 else "CURRENT"
        record.as_of = as_of

        # Never overwrite CLOSED or WRITE_OFF portfolio stages.
        if account.account_lifecycle not in ("CLOSED", "WRITE_OFF"):
            if dpd == 0:
                if account.account_lifecycle in ("DELINQUENT", "NPA"):
                    account.account_lifecycle = "ACTIVE"
            elif dpd >= 90:
                account.account_lifecycle = "NPA"
            else:
                account.account_lifecycle = "DELINQUENT"
        if dpd != old_dpd:
            EventService(self.session).emit(
                "dpd.changed",
                dedupe_key=f"dpd.changed:{account_id}:{as_of.isoformat()}:{dpd}",
                account_id=account_id,
                payload={"old_dpd": old_dpd, "new_dpd": dpd,
                         "bucket": bucket_for(dpd),
                         "overdue_amount_paise": record.overdue_amount_paise})
        self.session.flush()
        return record

    def update_buckets(self, account_id: str) -> Delinquency:
        """Bucket job: refresh the per-bucket balances and sync controls."""
        account = self.session.get(Account, account_id)
        record = self.get(account_id)
        if not account or not record:
            raise NotFound("no ageing record for account",
                           details={"account_id": account_id})

        bucket = bucket_for(record.dpd)
        old_bucket = record.bucket
        record.bucket = bucket

        self._sync_bucket_balances(account_id, record)
        if old_bucket != bucket:
            self._record_bucket_change(account_id, old_bucket, bucket, record.dpd,
                                       record.overdue_amount_paise)
        self._sync_block_codes(account, record.dpd, bucket)
        self.session.flush()
        return record

    def _sync_bucket_balances(self, account_id: str, record: Delinquency) -> None:
        """One row per bucket holding balance, refreshed from the current ageing."""
        by_bucket = self.overdue_by_bucket(account_id, record.as_of or clock.today())
        existing = {row.bucket: row for row in self.session.scalars(
            select(BucketBalance).where(BucketBalance.account_id == account_id))}

        for name, entry in by_bucket.items():
            row = existing.get(name)
            if not row:
                row = BucketBalance(bucket_balance_id=new("bucket"),
                                    account_id=account_id, bucket=name)
                self.session.add(row)
            row.principal_paise = entry["components"]["principal"]
            row.cash_principal_paise = entry["components"]["cash_principal"]
            row.emi_principal_paise = entry["components"]["emi_principal"]
            row.emi_interest_paise = entry["components"]["emi_interest"]
            row.fee_paise = entry["components"]["fee"]
            row.charge_paise = entry["components"]["charge"]
            row.gst_paise = entry["components"]["gst"]
            row.total_paise = sum(entry["components"].values())
            row.bill_count = entry["bill_count"]
            row.max_dpd = entry["max_dpd"]
            row.oldest_due_date = entry["oldest_due_date"]
            row.as_of = record.as_of or clock.today()

        for name, row in existing.items():
            if name not in by_bucket:
                self.session.delete(row)
        self.session.flush()

    def recompute(self, account_id: str, *, as_of: date | None = None) -> Delinquency:
        """Both steps, for callers that are not running the batch."""
        self.update_dpd(account_id, as_of=as_of)
        return self.update_buckets(account_id)

    def _record_bucket_change(self, account_id: str, old: str, new_bucket: str,
                              dpd: int, amount: int) -> None:
        self.session.add(BucketBalanceAudit(
            bucket_balance_audit_id=new("bucket"),
            account_id=account_id,
            old_bucket=old,
            new_bucket=new_bucket,
            dpd=dpd,
            amount_paise=amount,
            event=f"{new_bucket}" if new_bucket != "CURRENT" else f"{old}_EXIT",
        ))

    def _mapping(self, program_id: str) -> list[dict]:
        policy = PolicyEngine(self.session).optional(
            program_id, "DELINQUENCY_BLOCK_CODE_V1")
        if not policy:
            return []
        return list(policy.rules.get("apply_map", []))

    def desired_alias(self, program_id: str, dpd: int) -> str | None:
        selected = None
        for entry in sorted(self._mapping(program_id),
                            key=lambda e: int(e.get("min_dpd", 0))):
            if dpd >= int(entry.get("min_dpd", 0)):
                selected = entry.get("block_code_alias")
        return selected

    def _sync_block_codes(self, account: Account, dpd: int, bucket: str) -> None:
        desired = self.desired_alias(account.program_id, dpd)
        active = [a for a in self.block_codes.active_codes(account.account_id)
                  if a.entry_event.startswith("DELINQUENCY")]

        # Remove system-applied temporary delinquency codes that no longer apply.
        from cms.models import BlockCode
        defs_by_id = {c.block_code_id: c for c in self.session.scalars(
            select(BlockCode).where(BlockCode.program_id == account.program_id))}
        for applied in active:
            defn = defs_by_id.get(applied.block_code_id)
            alias = defn.block_code_alias_name if defn else None
            if alias != desired and (not defn or defn.block_code_type != "PERMANENT"):
                self.block_codes.remove(
                    applied.applied_block_code_id,
                    reason=f"dpd {dpd} no longer requires {alias}",
                    actor="system", event="DELINQUENCY")

        if desired:
            current_aliases = {
                defs_by_id[a.block_code_id].block_code_alias_name
                for a in self.block_codes.active_codes(account.account_id)
                if a.block_code_id in defs_by_id}
            if desired not in current_aliases:
                self.block_codes.apply(
                    account_id=account.account_id, alias=desired,
                    reason=f"DPD {dpd} ({bucket})", actor="system",
                    event="DELINQUENCY", allow_permanent=True)

    def create_ots_case(self, account_id: str, *, agreed_settlement_paise: int,
                        payment_due_date: date, approval_ref: str | None = None,
                        actor: str = "collections.mgr",
                        reason: str = "One-time settlement") -> OtsCase:
        from cms.services.ledger import LedgerService
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        outstanding = LedgerService(self.session).balance(account_id).total_outstanding_paise
        if outstanding <= 0:
            raise Conflict("account has no outstanding balance to settle",
                           code="NO_OUTSTANDING_FOR_OTS")
        if agreed_settlement_paise > outstanding:
            raise Conflict("agreed OTS amount cannot exceed total outstanding",
                           code="OTS_EXCEEDS_OUTSTANDING")
        case = OtsCase(
            ots_case_id=new("ots"),
            account_id=account_id,
            total_outstanding_paise=outstanding,
            agreed_settlement_paise=agreed_settlement_paise,
            waived_amount_paise=outstanding - agreed_settlement_paise,
            payment_due_date=payment_due_date,
            status="APPROVED" if approval_ref else "PENDING_APPROVAL",
            approval_ref=approval_ref,
            approved_by=actor if approval_ref else None,
            reason=reason,
        )
        self.session.add(case)
        self.session.flush()
        return case

    def write_off(self, account_id: str, *, reason: str, actor: str,
                  approval_ref: str | None = None,
                  operation_id: str | None = None) -> dict:
        from cms.domain.chart import LedgerCode
        from cms.domain.enums import LedgerEvent
        from cms.services.ledger import LedgerService, Line
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        if account.account_lifecycle == "WRITE_OFF":
            raise Conflict("account is already written off", code="ALREADY_WRITTEN_OFF")
        ledger = LedgerService(self.session)
        outstanding = ledger.balance(account_id).total_outstanding_paise
        voucher_id = None
        if outstanding > 0:
            from cms.domain.chart import RECEIVABLE_CODES
            lines = []
            for code in RECEIVABLE_CODES:
                bal = ledger.code_balance(account_id, code)
                if bal > 0:
                    lines.append(Line(code, "C", bal, component="ADJUSTMENT"))
            total_written_off = sum(l.amount_paise for l in lines)
            if total_written_off > 0:
                lines.append(Line(LedgerCode.CHARGE.value, "D", total_written_off,
                                  component="ADJUSTMENT"))
                v = ledger.post_voucher(
                    account=account, event_type=LedgerEvent.REVERSAL.value,
                    lines=lines, narrative=f"account write-off by {actor}: {reason}",
                    source_type="WRITE_OFF", source_id=account_id,
                    operation_id=operation_id)
                voucher_id = v.voucher_id
        account.account_lifecycle = "WRITE_OFF"
        account.account_status = "WRITE_OFF_CLOSED"
        account.closure_reason = f"WRITE_OFF: {reason} (ref={approval_ref or 'none'})"
        self.session.flush()
        return {"account_id": account_id, "written_off_paise": outstanding,
                "voucher_id": voucher_id, "account_lifecycle": account.account_lifecycle}

    def run_all(self, *, as_of: date | None = None) -> dict:
        as_of = as_of or clock.today()
        accounts = list(self.session.scalars(
            select(Account).where(
                Account.account_lifecycle.in_(["ACTIVE", "DELINQUENT", "NPA"]))))
        changed = []
        for account in accounts:
            record = self.recompute(account.account_id, as_of=as_of)
            if record.dpd > 0:
                changed.append({"account_id": account.account_id,
                                "dpd": record.dpd, "bucket": record.bucket})
        return {"as_of": as_of.isoformat(), "accounts_evaluated": len(accounts),
                "delinquent": changed}
