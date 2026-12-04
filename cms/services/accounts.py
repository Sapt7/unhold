"""Account lifecycle, closure readiness and the account 360 view.

An account is always created against exactly one program, and therefore inherits
that program's policies, billing configuration, GST mode and block codes.

Closure readiness is evaluated server-side from the ledger, the limits, the loans
and the block codes. A client that assembled it from four endpoints would
eventually disagree with the engine about whether an account may close.
"""
from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core import clock
from cms.core.errors import Conflict, NotFound
from cms.core.ids import new
from cms.models import (Account, AppliedBlockCode, Card, Customer, Dispute, Loan, Program)
from cms.services.billing import BillingService
from cms.services.ledger import LedgerService
from cms.services.limits import LimitsService


class AccountService:
    def __init__(self, session: Session):
        self.session = session
        self.limits = LimitsService(session)
        self.ledger = LedgerService(session)

    def create(self, *, customer_id: str, program_id: str,
               allocated_limit_paise: int, cash_limit_paise: int = 0,
               currency: str = "INR", bill_type: str | None = None,
               open_date: date | None = None) -> Account:
        customer = self.session.get(Customer, customer_id)
        if not customer:
            raise NotFound("customer not found", details={"customer_id": customer_id})
        program = self.session.get(Program, program_id)
        if not program:
            raise NotFound("program not found", details={"program_id": program_id})
        if customer.program_id != program_id:
            raise Conflict("customer does not belong to this program",
                           code="CUSTOMER_PROGRAM_MISMATCH",
                           details={"customer_program_id": customer.program_id})
        if customer.customer_status != "ACTIVE":
            raise Conflict("customer is not active", code="CUSTOMER_NOT_ACTIVE")
        if customer.customer_kyc_status not in ("ACTIVE", "VERIFIED"):
            raise Conflict("customer KYC is not active", code="KYC_NOT_ACTIVE",
                           details={"customer_kyc_status": customer.customer_kyc_status})
        if allocated_limit_paise <= 0:
            raise Conflict("allocated limit must be positive", code="INVALID_LIMIT")

        today = open_date or clock.today()
        account = Account(
            account_id=new("account"), customer_id=customer_id,
            program_id=program_id, client_id=program.client_id,
            account_status="ACTIVE", account_lifecycle="ACTIVE",
            currency=currency, account_open_date=today,
            interest_free_days=program.interest_free_days,
            bill_type=bill_type or program.default_bill_type)
        self.session.add(account)
        self.session.flush()
        self.limits.open(account.account_id, allocated_limit_paise, cash_limit_paise)
        from cms.services.channel_limits import ChannelLimitService

        ChannelLimitService(self.session).ensure_defaults(account.account_id)
        return account

    def get(self, account_id: str) -> Account:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        return account

    # -- closure -----------------------------------------------------------
    def closure_blockers(self, account_id: str) -> list[dict]:
        self.get(account_id)
        balance = self.ledger.balance(account_id)
        limits = self.limits.get(account_id)
        blockers: list[dict] = []

        if balance.total_outstanding_paise > 0:
            blockers.append({"code": "OUTSTANDING_BALANCE",
                             "message": "account has an outstanding balance",
                             "amount_paise": balance.total_outstanding_paise})
        if balance.authorised_paise > 0:
            blockers.append({"code": "PENDING_AUTHORISATION",
                             "message": "authorisations are still open",
                             "amount_paise": balance.authorised_paise})
        if balance.unallocated_repayment_paise > 0:
            blockers.append({"code": "CREDIT_BALANCE",
                             "message": "unallocated credit must be allocated or refunded",
                             "amount_paise": balance.unallocated_repayment_paise})
        if balance.surplus_paise > 0:
            blockers.append({"code": "SURPLUS_BALANCE",
                             "message": "surplus balance must be refunded to the customer",
                             "amount_paise": balance.surplus_paise})

        loans = list(self.session.scalars(
            select(Loan).where(Loan.account_id == account_id,
                               Loan.loan_status.in_(["OPEN", "ACTIVE"]))))
        if loans:
            blockers.append({"code": "ACTIVE_LOANS",
                             "message": f"{len(loans)} active loan(s) must be closed",
                             "count": len(loans),
                             "amount_paise": sum(l.outstanding_principal_paise
                                                 for l in loans)})

        open_disputes = list(self.session.scalars(
            select(Dispute).where(Dispute.account_id == account_id,
                                  Dispute.dispute_status == "OPEN")))
        if open_disputes or limits.account_hold_dispute > 0 or limits.account_hold_surplus > 0:
            blockers.append({"code": "OPEN_DISPUTES",
                             "message": "open disputes or dispute holds must be resolved",
                             "count": len(open_disputes),
                             "amount_paise": limits.account_hold_dispute + limits.account_hold_surplus})

        account_codes = [b for b in self.session.scalars(
            select(AppliedBlockCode).where(
                AppliedBlockCode.account_id == account_id,
                AppliedBlockCode.status == "ACTIVE"))
            if b.block_code_level == "ACCOUNT"]
        if account_codes:
            blockers.append({"code": "ACCOUNT_BLOCK_CODE",
                             "message": "an account-level block code is active",
                             "count": len(account_codes)})
        return blockers

    def close(self, account_id: str, *, reason: str, actor: str) -> Account:
        account = self.get(account_id)
        if account.account_lifecycle == "CLOSED":
            raise Conflict("account is already closed", code="ACCOUNT_ALREADY_CLOSED")
        blockers = self.closure_blockers(account_id)
        if blockers:
            raise Conflict("account cannot be closed",
                           code="CLOSURE_PRECONDITIONS_NOT_MET",
                           details={"blockers": blockers})
        account.account_status = "USER_CLOSED"
        account.account_lifecycle = "CLOSED"
        account.closed_at = datetime.now(timezone.utc)
        account.closure_reason = f"{reason} (by {actor})"
        for card in self.session.scalars(select(Card).where(Card.account_id == account_id)):
            if card.card_status not in ("PERM_BLOCKED", "EXPIRED"):
                card.card_status = "PERM_BLOCKED"
        self.session.flush()
        return account

    def set_status(self, account_id: str, *, status: str, lifecycle: str | None,
                   reason: str | None = None) -> Account:
        valid_statuses = {"ACTIVE", "SUSPENDED", "USER_CLOSED", "BANK_CLOSED",
                          "WRITE_OFF_CLOSED", "EXPIRED"}
        valid_lifecycles = {"ACTIVE", "DELINQUENT", "NPA", "WRITE_OFF", "CLOSED"}
        if status not in valid_statuses:
            raise Conflict(f"invalid account status {status!r}", code="INVALID_STATUS")
        if lifecycle and lifecycle not in valid_lifecycles:
            raise Conflict(f"invalid account lifecycle {lifecycle!r}", code="INVALID_LIFECYCLE")
        account = self.get(account_id)
        account.account_status = status
        if lifecycle:
            account.account_lifecycle = lifecycle
        if reason:
            account.closure_reason = reason
        self.session.flush()
        return account

    # -- view --------------------------------------------------------------
    def view(self, account_id: str) -> dict:
        account = self.get(account_id)
        program = self.session.get(Program, account.program_id)
        bills = BillingService(self.session).list_bills(account_id, limit=12)
        return {
            "account": account,
            "program": program,
            "limits": self.limits.snapshot(account_id),
            "balance": self.ledger.balance(account_id).to_dict(),
            "books": self.ledger.books(account_id),
            "bills": bills,
            "closure_blockers": self.closure_blockers(account_id),
        }
