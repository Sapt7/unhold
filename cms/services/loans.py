"""EMI and loan management, driven by optional program policies.

Three policies may be attached to a program, each independently optional:

* ``LOAN_STANDARD`` - whether the program lends at all, and on what terms
  (rate, tenure bounds, amount bounds, processing fee, eligibility conditions).
* ``LOAN_FORECLOSURE`` - whether a loan may be foreclosed, the fee code and the
  minimum seasoning.
* ``LOAN_CANCELLATION`` - the cancellation window and fee.

No loan policy means no lending: the absence of a policy is a decision, not a gap
to be filled with defaults.

Ledger shape
------------
Conversion moves principal out of the revolving receivable into the instalment
receivable::

    debit  EMI_PRINCIPAL   credit PRINCIPAL

Each instalment then moves its principal back to the receivable and books the
finance charge and tax::

    debit  PRINCIPAL (principal)   credit EMI_PRINCIPAL
    debit  PRINCIPAL (interest)    credit EMI_INTEREST
    debit  PRINCIPAL (GST)         credit GST_CGST / GST_SGST

That keeps ``PRINCIPAL + EMI_PRINCIPAL`` equal to the customer's total outstanding
at every point, and it is why an EMI interest waiver has a real target to reverse.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core import clock
from cms.core.errors import Conflict, IllegalState, NotFound, PolicyDenied
from cms.core.ids import new
from cms.core.money import bp
from cms.domain.chart import LedgerCode
from cms.domain.enums import LedgerEvent, PolicyCategory
from cms.models import (Account, Client, LedgerEntry, Loan, LoanForeclosure,
                        LoanInstallment, Policy, Product, Program, Quote)
from cms.services.fees import FeeService, split_gst
from cms.services.ledger import LedgerService, Line
from cms.services.limits import LimitsService
from cms.services.policy import PolicyEngine

QUOTE_TTL_MINUTES = 30
FORECLOSURE_TTL_DAYS = 7


def emi_paise(principal_paise: int, annual_rate_bp: int, tenure_months: int) -> int:
    if tenure_months <= 0:
        raise Conflict("tenure must be at least one month", code="INVALID_TENURE")
    if annual_rate_bp == 0:
        return int((Decimal(principal_paise) / tenure_months).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP))
    r = Decimal(annual_rate_bp) / Decimal(120000)
    n = Decimal(tenure_months)
    factor = (1 + r) ** int(n)
    return int((Decimal(principal_paise) * r * factor / (factor - 1)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP))


def period_days(start: date, end: date, day_count: str) -> tuple[int, int]:
    """Days in the period and the year basis, for interest accrual."""
    if day_count == "THIRTY_360":
        return 30, 360
    actual = (end - start).days
    if day_count == "ACTUAL_360":
        return actual, 360
    if day_count == "ACTUAL_ACTUAL":
        return actual, (366 if date(end.year, 12, 31).timetuple().tm_yday == 366 else 365)
    return actual, 365  # ACTUAL_365


def build_schedule(principal_paise: int, annual_rate_bp: int, tenure_months: int,
                   first_emi_date: date, gst_bp: int = 1800,
                   day_count: str = "ACTUAL_365", start_date: date | None = None):
    """Amortisation with a configurable day-count convention.

    The EMI is fixed from the monthly rate, but interest accrues on the days
    actually in each period, so a 28-day February costs less than a 31-day month
    under the ACTUAL methods and exactly the same under THIRTY_360.
    """
    emi = emi_paise(principal_paise, annual_rate_bp, tenure_months)
    outstanding = principal_paise
    rate = Decimal(annual_rate_bp) / Decimal(10000)
    rows = []
    previous = start_date or first_emi_date
    for i in range(1, tenure_months + 1):
        due = _add_months(first_emi_date, i - 1)
        days, basis = period_days(previous, due, day_count)
        interest = int((Decimal(outstanding) * rate * Decimal(days)
                        / Decimal(basis)).quantize(Decimal("1"),
                                                   rounding=ROUND_HALF_UP))
        if i == tenure_months:
            principal_component = outstanding
            principal_component + interest
        else:
            principal_component = emi - interest
        principal_component = min(principal_component, outstanding)
        outstanding -= principal_component
        gst = bp(interest, gst_bp)
        rows.append({"installment_no": i, "due_date": due,
                     "principal_paise": principal_component,
                     "interest_paise": interest, "gst_paise": gst,
                     "days": days,
                     "total_paise": principal_component + interest + gst})
        previous = due
    return emi, rows


def _add_months(d: date, months: int) -> date:
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    return date(year, month, min(d.day, 28))


LOAN_PRODUCT_TYPES = ("PERSONAL_LOAN", "AUTO_LOAN", "HOME_LOAN", "LOAN")


class LoanService:
    def __init__(self, session: Session):
        self.session = session
        self.ledger = LedgerService(session)
        self.limits = LimitsService(session)
        self.fees = FeeService(session)
        self.policies = PolicyEngine(session)

    # -- reads -------------------------------------------------------------
    def get(self, loan_id: str) -> Loan:
        loan = self.session.get(Loan, loan_id)
        if not loan:
            raise NotFound("loan not found", details={"loan_id": loan_id})
        return loan

    def list_loans(self, account_id: str) -> list[Loan]:
        return list(self.session.scalars(
            select(Loan).where(Loan.account_id == account_id)
            .order_by(Loan.created_at.desc())))

    def schedule(self, loan_id: str) -> list[LoanInstallment]:
        return list(self.session.scalars(
            select(LoanInstallment).where(LoanInstallment.loan_id == loan_id)
            .order_by(LoanInstallment.installment_no)))

    # -- required policies -------------------------------------------------
    def loan_policy(self, program_id: str) -> Policy:
        policy = self.policies.loan_policy(program_id)
        if not policy:
            raise PolicyDenied(
                "this program has no loan policy, so it cannot lend",
                code="LOAN_POLICY_MISSING",
                details={"program_id": program_id})
        return policy

    def foreclosure_policy(self, program_id: str) -> Policy:
        policy = self.policies.foreclosure_policy(program_id)
        if not policy:
            raise PolicyDenied(
                "this program has no foreclosure policy",
                code="FORECLOSURE_POLICY_MISSING",
                details={"program_id": program_id})
        return policy

    def cancellation_policy(self, program_id: str) -> Policy:
        policy = self.policies.cancellation_policy(program_id)
        if not policy:
            raise PolicyDenied(
                "this program has no cancellation policy",
                code="CANCELLATION_POLICY_MISSING",
                details={"program_id": program_id})
        return policy

    # -- quote -------------------------------------------------------------
    def quote_conversion(self, account_id: str, *, entry_ids: list[str],
                         tenure_months: int) -> Quote:
        account, entries = self._validate_sources(account_id, entry_ids)
        policy = self.loan_policy(account.program_id)
        rules = policy.rules
        principal = sum(e.transaction_amount_paise for e in entries)

        if not (int(rules["min_amount_paise"]) <= principal <= int(rules["max_amount_paise"])):
            raise PolicyDenied(
                "amount is outside the program's loan policy bounds",
                code="LOAN_AMOUNT_NOT_ALLOWED",
                details={"principal_paise": principal,
                         "min_amount_paise": rules["min_amount_paise"],
                         "max_amount_paise": rules["max_amount_paise"]})
        if not (int(rules["min_tenure_months"]) <= tenure_months
                <= int(rules["max_tenure_months"])):
            raise PolicyDenied(
                "tenure is outside the program's loan policy bounds",
                code="LOAN_TENURE_NOT_ALLOWED",
                details={"tenure_months": tenure_months,
                         "min_tenure_months": rules["min_tenure_months"],
                         "max_tenure_months": rules["max_tenure_months"]})

        facts = self._eligibility_facts(account, principal, tenure_months)
        self.policies.require(policy, facts, action="loan conversion")

        program = self.session.get(Program, account.program_id)
        rate = self.rate_for(policy, tenure_months, account.program_id)
        day_count = rules.get("day_count", "ACTUAL_365")
        first_emi = _add_months(clock.today(), 1)
        emi, rows = build_schedule(principal, rate, tenure_months, first_emi,
                                   program.gst_bp, day_count,
                                   start_date=clock.today())
        interest = sum(r["interest_paise"] for r in rows)
        gst = sum(r["gst_paise"] for r in rows)

        quote = Quote(
            quote_id=new("quote"), account_id=account_id,
            quote_type="LOAN_CONVERSION", amount_paise=principal,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=QUOTE_TTL_MINUTES),
            payload={
                "entry_ids": entry_ids,
                "policy_id": policy.policy_id,
                "policy_code": policy.policy_code,
                "tenure_months": tenure_months,
                "roi_bp": rate,
                "emi_amount_paise": emi,
                "principal_paise": principal,
                "total_interest_paise": interest,
                "gst_on_interest_paise": gst,
                "total_payable_paise": principal + interest + gst,
                "first_emi_paise": rows[0]["total_paise"],
                "processing_fee_code": rules.get("processing_fee_code"),
                "day_count": day_count,
                "program_id": account.program_id,
            })
        self.session.add(quote)
        self.session.flush()
        return quote

    def _validate_sources(self, account_id: str, entry_ids: list[str]):
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        if not entry_ids:
            raise Conflict("at least one source entry is required",
                           code="MISSING_SOURCE_ENTRIES")
        entries = list(self.session.scalars(
            select(LedgerEntry).where(LedgerEntry.entry_id.in_(entry_ids))))
        if len(entries) != len(set(entry_ids)):
            raise NotFound("one or more source entries were not found",
                           code="SOURCE_ENTRY_NOT_FOUND")
        for entry in entries:
            if entry.account_id != account_id:
                raise Conflict("source entry belongs to another account",
                               code="CROSS_ACCOUNT_ENTRY")
            if entry.ledger_code != LedgerCode.PRINCIPAL.value or entry.entry_direction != "D":
                raise Conflict("only principal debits can be converted",
                               code="NOT_CONVERTIBLE",
                               details={"entry_id": entry.entry_id,
                                        "ledger_code": entry.ledger_code})
            if entry.component != "PURCHASE":
                raise Conflict("only purchase debits can be converted",
                               code="NOT_CONVERTIBLE",
                               details={"entry_id": entry.entry_id})
            if entry.reversal_of:
                raise Conflict("a reversal cannot be converted", code="NOT_CONVERTIBLE")

        converted = set()
        for loan in self.session.scalars(select(Loan).where(
                Loan.account_id == account_id,
                Loan.source_entry_ids.is_not(None))):
            converted.update(loan.source_entry_ids or [])
        clash = converted.intersection(entry_ids)
        if clash:
            raise Conflict("entry already converted to a loan",
                           code="ALREADY_CONVERTED",
                           details={"entry_ids": sorted(clash)})
        return account, entries

    def _eligibility_facts(self, account: Account, principal: int,
                           tenure: int) -> dict:
        from cms.services.delinquency import DelinquencyService

        record = DelinquencyService(self.session).get(account.account_id)
        return {
            "principal_paise": principal,
            "tenure_months": tenure,
            "account_lifecycle": account.account_lifecycle,
            "dpd": record.dpd if record else 0,
            "available_limit_paise": self.limits.get(account.account_id).open_to_buy,
            "account_age_days": (clock.today() - account.account_open_date).days,
        }

    # -- convert -----------------------------------------------------------
    def convert(self, account_id: str, *, quote_id: str, consent_ref: str | None = None,
                operation_id: str | None = None) -> Loan:
        quote = self.session.get(Quote, quote_id)
        if not quote:
            raise NotFound("quote not found", details={"quote_id": quote_id})
        if quote.account_id != account_id:
            raise Conflict("quote belongs to another account", code="QUOTE_ACCOUNT_MISMATCH")
        if quote.status != "ACTIVE":
            raise IllegalState("quote is no longer active",
                               details={"quote_id": quote_id, "status": quote.status})
        if quote.expires_at < datetime.now(timezone.utc):
            quote.status = "EXPIRED"
            raise IllegalState("quote has expired", code="QUOTE_EXPIRED",
                               details={"quote_id": quote_id})
        if quote.consumed_by_operation_id:
            raise Conflict("quote already used", code="QUOTE_ALREADY_CONSUMED")
        if not consent_ref:
            raise Conflict("explicit customer consent is required",
                           code="CONSENT_REQUIRED")

        payload = quote.payload
        account, entries = self._validate_sources(account_id, payload["entry_ids"])
        program = self.session.get(Program, account.program_id)
        self.session.get(Client, account.client_id)

        quote.consumed_by_operation_id = operation_id
        quote.status = "CONSUMED"

        today = clock.today()
        loan = Loan(
            loan_id=new("loan"), account_id=account_id, program_id=account.program_id,
            loan_policy_id=payload["policy_id"],
            loan_type="MULTIPLE_TRANSACTION" if len(entries) > 1 else "SINGLE_TRANSACTION",
            day_count=payload.get("day_count", "ACTUAL_365"),
            loan_status="OPEN", principal_paise=payload["principal_paise"],
            tenure_months=payload["tenure_months"], roi_bp=payload["roi_bp"],
            emi_amount_paise=payload["emi_amount_paise"],
            total_interest_paise=payload["total_interest_paise"],
            total_payable_paise=payload["total_payable_paise"],
            outstanding_principal_paise=payload["principal_paise"],
            start_date=today, first_emi_date=_add_months(today, 1),
            source_entry_ids=payload["entry_ids"])
        self.session.add(loan)
        self.session.flush()

        self.ledger.post_voucher(
            account=account, event_type=LedgerEvent.EMI_BOOKING.value,
            lines=[
                Line(LedgerCode.EMI_PRINCIPAL.value, "D", payload["principal_paise"],
                     component="EMI"),
                Line(LedgerCode.PRINCIPAL.value, "C", payload["principal_paise"],
                     component="ADJUSTMENT"),
            ],
            narrative=f"EMI conversion of {len(entries)} purchase(s)",
            source_type="LOAN", source_id=loan.loan_id, operation_id=operation_id)

        # Rule: the converted principal leaves Used and is ring-fenced in the
        # EMI hold, so it cannot be spent again.
        self.limits.convert_to_emi(account_id, payload["principal_paise"])

        _, rows = build_schedule(loan.principal_paise, loan.roi_bp,
                                 loan.tenure_months, loan.first_emi_date,
                                 program.gst_bp, loan.day_count or "ACTUAL_365",
                                 start_date=loan.start_date)
        for row in rows:
            self.session.add(LoanInstallment(
                installment_id=new("installment"), loan_id=loan.loan_id,
                installment_no=row["installment_no"], due_date=row["due_date"],
                principal_paise=row["principal_paise"],
                interest_paise=row["interest_paise"], gst_paise=row["gst_paise"],
                total_paise=row["total_paise"],
                installment_status="SCHEDULED"))

        processing_fee_code = payload.get("processing_fee_code")
        if processing_fee_code:
            self.fees.charge(account_id, fee_code=processing_fee_code,
                             base_amount_paise=loan.principal_paise,
                             reference=loan.loan_id, operation_id=operation_id,
                             narrative=f"processing fee for loan {loan.loan_id}")

        self.post_installment(loan.loan_id, 1, operation_id=operation_id)
        return loan

    # -- rate card ---------------------------------------------------------
    def finance_charge_apr(self, program_id: str) -> int | None:
        """The APR configured on the financial charge in the fee policy."""
        policy = self.policies.optional(program_id, "FINANCIAL_CHARGE",
                                        category=PolicyCategory.FEE)
        if not policy:
            return None
        value = policy.rules.get("apr_bp")
        return int(value) if value is not None else None

    def rate_for(self, policy: Policy, tenure_months: int,
                 program_id: str) -> int:
        """The APR for a tenure.

        The loan policy's ladder wins; a tenure it does not offer is refused rather
        than silently priced. Without a ladder the flat ``roi_bp`` applies, and if
        that is absent the APR comes from the financial charge in the fee policy.
        """
        ladder = policy.rules.get("tenures") or []
        if ladder:
            for row in ladder:
                if int(row["months"]) == tenure_months:
                    return int(row["apr_bp"])
            raise Conflict(
                "that tenure is not offered by this loan program",
                code="TENURE_NOT_OFFERED",
                details={"tenure_months": tenure_months,
                         "offered": [int(r["months"]) for r in ladder],
                         "min": policy.rules.get("min_tenure_months"),
                         "max": policy.rules.get("max_tenure_months")})
        if policy.rules.get("roi_bp"):
            return int(policy.rules["roi_bp"])
        apr = self.finance_charge_apr(program_id)
        if apr:
            return apr
        raise Conflict("no interest rate is configured for this program",
                       code="RATE_NOT_CONFIGURED")

    # -- loan programs -----------------------------------------------------
    def disburse(self, account_id: str, *, principal_paise: int,
                 tenure_months: int, operation_id: str | None = None) -> Loan:
        """Originate a loan on a loan program: cash out, receivable in.

        This is the loan-book equivalent of a card conversion, and deliberately a
        different path: there is no purchase to convert, so the principal is
        disbursed and becomes owed immediately rather than being ring-fenced.
        """
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        program = self.session.get(Program, account.program_id)
        product = (self.session.get(Product, program.product_id)
                   if program else None)
        if not program or not product or product.product_type not in LOAN_PRODUCT_TYPES:
            raise Conflict("disbursement is only available on a loan program",
                           code="NOT_A_LOAN_PROGRAM",
                           details={"program_id": account.program_id})

        policy = self.loan_policy(account.program_id)
        rules = policy.rules
        if not (rules["min_amount_paise"] <= principal_paise
                <= rules["max_amount_paise"]):
            raise Conflict("amount is outside the policy limits",
                           code="LOAN_AMOUNT_OUT_OF_RANGE",
                           details={"min_paise": rules["min_amount_paise"],
                                    "max_paise": rules["max_amount_paise"]})
        if not (rules["min_tenure_months"] <= tenure_months
                <= rules["max_tenure_months"]):
            raise Conflict("tenure is outside the policy limits",
                           code="LOAN_TENURE_OUT_OF_RANGE")

        facts = self._eligibility_facts(account, principal_paise, tenure_months)
        self.policies.require(policy, facts, action="loan disbursement")

        day_count = rules.get("day_count", "ACTUAL_365")
        today = clock.today()
        rate = self.rate_for(policy, tenure_months, account.program_id)
        first_emi = _add_months(today, 1)
        emi, rows = build_schedule(principal_paise, rate, tenure_months, first_emi,
                                   program.gst_bp, day_count, start_date=today)
        loan = Loan(
            loan_id=new("loan"), account_id=account_id, program_id=account.program_id,
            loan_policy_id=policy.policy_id, loan_type="LOAN_PROGRAM",
            loan_origin="LOAN_PROGRAM", day_count=day_count, loan_status="OPEN",
            principal_paise=principal_paise, tenure_months=tenure_months,
            roi_bp=rate, emi_amount_paise=emi,
            total_interest_paise=sum(r["interest_paise"] for r in rows),
            total_payable_paise=sum(r["total_paise"] for r in rows),
            outstanding_principal_paise=principal_paise,
            start_date=today, first_emi_date=first_emi, source_entry_ids=[])
        self.session.add(loan)
        self.session.flush()

        # Cash leaves the bank, the receivable enters the loan book.
        self.ledger.post_voucher(
            account=account, event_type=LedgerEvent.DISBURSEMENT.value,
            lines=[Line(LedgerCode.EMI_PRINCIPAL.value, "D", principal_paise,
                        component="EMI"),
                   Line(LedgerCode.BANK_CLEARING.value, "C", principal_paise,
                        component="PURCHASE")],
            narrative=f"loan disbursement {loan.loan_id}",
            source_type="LOAN", source_id=loan.loan_id, operation_id=operation_id)
        self.limits.consume(account_id, principal_paise)

        for row in rows:
            self.session.add(LoanInstallment(
                installment_id=new("installment"), loan_id=loan.loan_id,
                installment_no=row["installment_no"], due_date=row["due_date"],
                principal_paise=row["principal_paise"],
                interest_paise=row["interest_paise"], gst_paise=row["gst_paise"],
                total_paise=row["total_paise"],
                installment_status="SCHEDULED"))
        self.session.flush()
        return loan

    # -- instalments -------------------------------------------------------
    def post_installment(self, loan_id: str, installment_no: int, *,
                         operation_id: str | None = None) -> LoanInstallment:
        loan = self.get(loan_id)
        installment = self.session.scalar(
            select(LoanInstallment).where(LoanInstallment.loan_id == loan_id,
                                          LoanInstallment.installment_no == installment_no))
        if not installment:
            raise NotFound("instalment not found",
                           details={"loan_id": loan_id, "installment_no": installment_no})
        if installment.installment_status != "SCHEDULED":
            raise Conflict("instalment already posted",
                           code="INSTALMENT_ALREADY_POSTED",
                           details={"status": installment.installment_status})

        account = self.session.get(Account, loan.account_id)
        self.session.get(Program, account.program_id)
        client = self.session.get(Client, account.client_id)
        gst = split_gst(installment.gst_paise, client.gst_mode)

        lines = [
            Line(LedgerCode.EMI_DUE_PRINCIPAL.value, "D", installment.principal_paise,
                 component="EMI", narrative=f"EMI {installment_no} principal"),
            Line(LedgerCode.EMI_PRINCIPAL.value, "C", installment.principal_paise,
                 component="EMI", narrative=f"EMI {installment_no} principal"),
            Line(LedgerCode.EMI_INTEREST_RECEIVABLE.value, "D", installment.interest_paise,
                 component="INTEREST", narrative=f"EMI {installment_no} interest"),
            Line(LedgerCode.EMI_INTEREST.value, "C", installment.interest_paise,
                 component="INTEREST", narrative=f"EMI {installment_no} interest"),
            Line(LedgerCode.GST_RECEIVABLE.value, "D", installment.gst_paise,
                 component="TAX", narrative=f"GST on EMI {installment_no} interest"),
        ]
        if gst["CGST"]:
            lines.append(Line(LedgerCode.GST_CGST.value, "C", gst["CGST"],
                              component="TAX"))
        if gst["SGST"]:
            lines.append(Line(LedgerCode.GST_SGST.value, "C", gst["SGST"],
                              component="TAX"))
        if gst["IGST"]:
            lines.append(Line(LedgerCode.GST_IGST.value, "C", gst["IGST"],
                              component="TAX"))

        self.ledger.post_voucher(
            account=account, event_type=LedgerEvent.EMI_BOOKING.value, lines=lines,
            narrative=f"EMI {installment_no}/{loan.tenure_months} for loan {loan.loan_id}",
            source_type="LOAN_INSTALLMENT", source_id=installment.installment_id,
            operation_id=operation_id)

        installment.installment_status = "POSTED"

        # Rule: an instalment releases EMI hold into Used; the finance charge and
        # its GST are new receivables, and policy decides if they hit the limit.
        from cms.services import inclusion

        if loan.loan_origin != "LOAN_PROGRAM":
            self.limits.post_emi(account.account_id, installment.principal_paise)
        extra = 0
        if inclusion.includes(self.session, account.program_id, "emi_interest"):
            extra += installment.interest_paise
        if installment.gst_paise and inclusion.includes(self.session, account.program_id,
                                                        "gst"):
            extra += installment.gst_paise
        if extra:
            self.limits.consume(account.account_id, extra, allow_overlimit=True)

        loan.outstanding_principal_paise = max(
            0, loan.outstanding_principal_paise - installment.principal_paise)
        if loan.outstanding_principal_paise == 0:
            remaining_sched = self.session.scalar(
                select(LoanInstallment).where(
                    LoanInstallment.loan_id == loan.loan_id,
                    LoanInstallment.installment_status == "SCHEDULED"))
            if not remaining_sched:
                loan.loan_status = "CLOSED"
                loan.closure_type = "PAID_OFF"
                loan.closed_at = datetime.now(timezone.utc)
        self.session.flush()
        return installment

    def post_due_installments(self, as_of: date) -> int:
        """Batch helper: post all scheduled instalments due on or before ``as_of``."""
        due_rows = list(self.session.scalars(
            select(LoanInstallment).join(Loan, Loan.loan_id == LoanInstallment.loan_id).where(
                Loan.loan_status.in_(["OPEN", "ACTIVE"]),
                LoanInstallment.installment_status == "SCHEDULED",
                LoanInstallment.due_date <= as_of)
            .order_by(LoanInstallment.due_date, LoanInstallment.installment_no)))
        posted = 0
        for row in due_rows:
            self.post_installment(row.loan_id, row.installment_no)
            posted += 1
        return posted

    # -- foreclosure -------------------------------------------------------
    def _assert_loan_flag(self, policy: Policy, flag: str, action: str) -> None:
        if policy.rules.get(flag) is False:
            raise PolicyDenied(
                f"this loan program does not permit {action}",
                code="LOAN_NOT_" + action.upper().replace(" ", "_"),
                details={"policy_id": policy.policy_id, "flag": flag})

    def quote_foreclosure(self, loan_id: str) -> LoanForeclosure:
        loan = self.get(loan_id)
        if loan.loan_status not in ("OPEN", "ACTIVE"):
            raise IllegalState("only open loans can be foreclosed",
                               details={"loan_status": loan.loan_status})
        account = self.session.get(Account, loan.account_id)
        lending = self.loan_policy(account.program_id)
        self._assert_loan_flag(lending, "foreclosable", "foreclosure")
        policy = self.foreclosure_policy(account.program_id)

        today = clock.today()
        seasoned = (today - loan.start_date).days
        min_days = int(policy.rules.get("min_seasoning_days", 0))
        if seasoned < min_days:
            raise PolicyDenied("loan is not seasoned enough to foreclose",
                               code="FORECLOSURE_NOT_ALLOWED",
                               details={"seasoned_days": seasoned,
                                        "min_seasoning_days": min_days})
        conditions = policy.rules.get("conditions")
        if conditions:
            from cms.services.delinquency import DelinquencyService
            dlq = DelinquencyService(self.session).get(account.account_id)
            self.policies.require(
                policy, {"seasoned_days": seasoned,
                         "principal_paise": loan.outstanding_principal_paise,
                         "dpd": dlq.dpd if dlq else 0}, action="foreclosure")

        principal = loan.outstanding_principal_paise
        fee = 0
        gst = 0
        fee_code = policy.rules.get("fee_code")
        if fee_code:
            fee_policy = self.fees.fee_policy(account.program_id, fee_code)
            fee = self.fees.compute(fee_policy, principal)
            program = self.session.get(Program, account.program_id)
            gst = bp(fee, int(fee_policy.rules.get("gst_bp", program.gst_bp)))

        record = LoanForeclosure(
            loan_foreclosure_id=new("foreclosure"), loan_id=loan.loan_id,
            account_id=account.account_id, policy_id=policy.policy_id,
            principal_outstanding_paise=principal,
            interest_outstanding_paise=0, foreclosure_fee_paise=fee,
            gst_on_fee_paise=gst, total_payable_paise=principal + fee + gst,
            valid_till=today + timedelta(days=FORECLOSURE_TTL_DAYS))
        self.session.add(record)
        self.session.flush()
        return record

    def execute_foreclosure(self, foreclosure_id: str, *, consent_ref: str | None = None,
                            operation_id: str | None = None) -> dict:
        record = self.session.get(LoanForeclosure, foreclosure_id)
        if not record:
            raise NotFound("foreclosure quote not found",
                           details={"foreclosure_id": foreclosure_id})
        if record.status != "QUOTED":
            raise Conflict("foreclosure quote already used", code="QUOTE_ALREADY_CONSUMED")
        if record.valid_till < clock.today():
            record.status = "EXPIRED"
            raise IllegalState("foreclosure quote has expired", code="QUOTE_EXPIRED")
        if not consent_ref:
            raise Conflict("explicit consent is required", code="CONSENT_REQUIRED")

        loan = self.get(record.loan_id)
        if loan.outstanding_principal_paise != record.principal_outstanding_paise:
            raise Conflict("loan principal changed since foreclosure quote was issued",
                           code="QUOTE_STALE",
                           details={"quoted_principal_paise": record.principal_outstanding_paise,
                                    "current_principal_paise": loan.outstanding_principal_paise})
        account = self.session.get(Account, loan.account_id)

        # 1. move the remaining principal from unmatured EMI_PRINCIPAL to EMI_DUE_PRINCIPAL
        self.ledger.post_voucher(
            account=account, event_type=LedgerEvent.FORECLOSURE.value,
            lines=[
                Line(LedgerCode.EMI_DUE_PRINCIPAL.value, "D",
                     record.principal_outstanding_paise, component="EMI"),
                Line(LedgerCode.EMI_PRINCIPAL.value, "C",
                     record.principal_outstanding_paise, component="EMI"),
            ],
            narrative=f"foreclosure principal for loan {loan.loan_id}",
            source_type="LOAN_FORECLOSURE", source_id=record.loan_foreclosure_id,
            operation_id=operation_id)

        # 2. foreclosure fee, if the policy charges one
        if record.foreclosure_fee_paise or record.gst_on_fee_paise:
            client = self.session.get(Client, account.client_id)
            gst = split_gst(record.gst_on_fee_paise, client.gst_mode)
            lines = [Line(LedgerCode.FEE_RECEIVABLE.value, "D", record.foreclosure_fee_paise,
                          component="FEE", narrative="Loan Foreclosure Fee"),
                     Line(LedgerCode.FEE.value, "C", record.foreclosure_fee_paise,
                          component="FEE", narrative="Loan Foreclosure Fee")]
            if record.gst_on_fee_paise:
                lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "D",
                                  record.gst_on_fee_paise, component="TAX",
                                  narrative="GST on Loan Foreclosure Fee"))
            if gst["CGST"]:
                lines.append(Line(LedgerCode.GST_CGST.value, "C", gst["CGST"],
                                  component="TAX"))
            if gst["SGST"]:
                lines.append(Line(LedgerCode.GST_SGST.value, "C", gst["SGST"],
                                  component="TAX"))
            if gst["IGST"]:
                lines.append(Line(LedgerCode.GST_IGST.value, "C", gst["IGST"],
                                  component="TAX"))
            self.ledger.post_voucher(
                account=account, event_type=LedgerEvent.FEE_CHARGE.value, lines=lines,
                narrative="Loan Foreclosure Fee",
                source_type="LOAN_FORECLOSURE", source_id=record.loan_foreclosure_id,
                operation_id=operation_id)

        # 3. money in, then applied against the exact receivables
        total = record.total_payable_paise
        receipt = self.ledger.post_voucher(
            account=account, event_type=LedgerEvent.REPAYMENT_RECEIPT.value,
            lines=[Line(LedgerCode.BANK_CLEARING.value, "D", total, component="PAYMENT"),
                   Line(LedgerCode.REPAYMENT.value, "C", total, component="PAYMENT")],
            narrative=f"foreclosure payment for loan {loan.loan_id}",
            source_type="LOAN_FORECLOSURE", source_id=record.loan_foreclosure_id,
            operation_id=operation_id)

        settle_lines = [
            Line(LedgerCode.REPAYMENT.value, "D", total, component="PAYMENT"),
            Line(LedgerCode.EMI_DUE_PRINCIPAL.value, "C",
                 record.principal_outstanding_paise, component="PAYMENT"),
        ]
        if record.foreclosure_fee_paise:
            settle_lines.append(Line(LedgerCode.FEE_RECEIVABLE.value, "C",
                                     record.foreclosure_fee_paise, component="PAYMENT"))
        if record.gst_on_fee_paise:
            settle_lines.append(Line(LedgerCode.GST_RECEIVABLE.value, "C",
                                     record.gst_on_fee_paise, component="PAYMENT"))
        self.ledger.post_voucher(
            account=account, event_type=LedgerEvent.REPAYMENT_ALLOCATION.value,
            lines=settle_lines,
            narrative=f"foreclosure settlement for loan {loan.loan_id}",
            source_type="LOAN_FORECLOSURE", source_id=record.loan_foreclosure_id,
            operation_id=operation_id)

        if loan.loan_origin != "LOAN_PROGRAM":
            self.limits.post_emi(account.account_id, record.principal_outstanding_paise)

        loan.loan_status = "CLOSED"
        loan.closure_type = "FORECLOSED"
        loan.outstanding_principal_paise = 0
        loan.closed_at = datetime.now(timezone.utc)
        for inst in self.schedule(loan.loan_id):
            if inst.installment_status == "SCHEDULED":
                inst.installment_status = "FORECLOSED"
        record.status = "EXECUTED"
        record.executed_at = datetime.now(timezone.utc)
        record.voucher_id = receipt.voucher_id
        self.limits.release_used(account.account_id, record.principal_outstanding_paise)
        self.session.flush()

        return {"loan_id": loan.loan_id,
                "loan_foreclosure_id": record.loan_foreclosure_id,
                "amount_paid_paise": total,
                "voucher_id": receipt.voucher_id,
                "status": loan.loan_status,
                "closure_type": loan.closure_type}

    # -- cancellation ------------------------------------------------------
    def cancel(self, loan_id: str, *, reason: str,
               operation_id: str | None = None) -> Loan:
        loan = self.get(loan_id)
        if loan.loan_status not in ("OPEN", "ACTIVE"):
            raise IllegalState("only open loans can be cancelled",
                               details={"loan_status": loan.loan_status})
        account = self.session.get(Account, loan.account_id)
        lending = self.loan_policy(account.program_id)
        self._assert_loan_flag(lending, "cancellable", "cancellation")
        policy = self.cancellation_policy(account.program_id)
        window = int(policy.rules.get("window_days", 0))
        age = (clock.today() - loan.start_date).days
        if age > window:
            raise PolicyDenied(
                "loan is outside the cancellation window",
                code="CANCELLATION_WINDOW_CLOSED",
                details={"age_days": age, "window_days": window})

        # Unwind remaining EMI_PRINCIPAL on ledger and release EMI hold
        remaining_principal = loan.outstanding_principal_paise
        if remaining_principal > 0:
            if loan.loan_origin == "LOAN_PROGRAM":
                self.ledger.post_voucher(
                    account=account, event_type=LedgerEvent.REVERSAL.value,
                    lines=[
                        Line(LedgerCode.BANK_CLEARING.value, "D", remaining_principal,
                             component="EMI"),
                        Line(LedgerCode.EMI_PRINCIPAL.value, "C", remaining_principal,
                             component="EMI"),
                    ],
                    narrative=f"loan cancellation reversal for {loan.loan_id}: {reason}",
                    source_type="LOAN_CANCELLATION", source_id=loan.loan_id,
                    operation_id=operation_id)
                self.limits.release_used(account.account_id, remaining_principal)
            else:
                self.ledger.post_voucher(
                    account=account, event_type=LedgerEvent.REVERSAL.value,
                    lines=[
                        Line(LedgerCode.PRINCIPAL.value, "D", remaining_principal,
                             component="PURCHASE"),
                        Line(LedgerCode.EMI_PRINCIPAL.value, "C", remaining_principal,
                             component="EMI"),
                    ],
                    narrative=f"EMI conversion cancellation for {loan.loan_id}: {reason}",
                    source_type="LOAN_CANCELLATION", source_id=loan.loan_id,
                    operation_id=operation_id)
                self.limits.post_emi(account.account_id, remaining_principal)

        fee_code = policy.rules.get("fee_code")
        if fee_code:
            self.fees.charge(account.account_id, fee_code=fee_code,
                             base_amount_paise=loan.principal_paise,
                             reference=loan.loan_id, operation_id=operation_id,
                             narrative=f"cancellation fee for loan {loan.loan_id}: {reason}")

        for inst in self.schedule(loan.loan_id):
            if inst.installment_status == "SCHEDULED":
                inst.installment_status = "CANCELLED"
        loan.outstanding_principal_paise = 0
        loan.loan_status = "CLOSED"
        loan.closure_type = "CANCELLED"
        loan.closed_at = datetime.now(timezone.utc)
        self.session.flush()
        return loan

    # -- views -------------------------------------------------------------
    def summary(self, loan: Loan) -> dict:
        return {"loan_id": loan.loan_id, "account_id": loan.account_id,
                "loan_type": loan.loan_type, "loan_status": loan.loan_status,
                "principal_paise": loan.principal_paise,
                "outstanding_principal_paise": loan.outstanding_principal_paise,
                "tenure_months": loan.tenure_months, "roi_bp": loan.roi_bp,
                "emi_amount_paise": loan.emi_amount_paise}
