"""Queries: answer, then log.

Every query the customer asks is answered from authoritative data and registered
as a service request with category QUERY, the catalogue type, the owning team and
the answer payload. "Answer a question" is therefore always traceable, and the
query catalogue doubles as the reporting taxonomy.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from cms.core.errors import NotFound, ValidationFailed
from cms.core.ids import new
from cms.domain import catalogue
from cms.models import Account, Card, LedgerEntry, ServiceRequest
from cms.services.billing import BillingService
from cms.services.delinquency import DelinquencyService
from cms.services.fees import FeeService
from cms.services.ledger import LedgerService
from cms.services.limits import LimitsService
from cms.services.loans import LoanService


class QueryService:
    def __init__(self, session: Session):
        self.session = session
        self.ledger = LedgerService(session)
        self.billing = BillingService(session)
        self.limits = LimitsService(session)
        self.loans = LoanService(session)
        self.fees = FeeService(session)
        self.delinquency = DelinquencyService(session)
        self.handlers = {
            "OUTSTANDING_BALANCE": self._outstanding_balance,
            "BILLED_OUTSTANDING": self._billed_outstanding,
            "UNBILLED_OUTSTANDING": self._unbilled_outstanding,
            "TOTAL_AMOUNT_DUE": self._total_amount_due,
            "MINIMUM_DUE": self._minimum_due,
            "PAYMENT_DUE_DATE": self._payment_due_date,
            "AVAILABLE_LIMIT": self._available_limit,
            "CASH_LIMIT": self._cash_limit,
            "LAST_PAYMENT": self._last_payment,
            "TRANSACTION_DETAILS": self._transaction_details,
            "STATEMENT_DETAILS": self._statement_details,
            "EMI_SCHEDULE": self._emi_schedule,
            "LOAN_OUTSTANDING": self._loan_outstanding,
            "LOAN_ELIGIBILITY": self._loan_eligibility,
            "CARD_STATUS": self._card_status,
            "DELINQUENCY_STATUS": self._delinquency_status,
            "FEE_EXPLANATION": self._fee_explanation,
            "TICKET_STATUS": self._ticket_status,
            "SURPLUS_BALANCE": self._surplus_balance,
            "BILLING_CYCLE_INFO": self._billing_cycle_info,
            "BLOCK_CODE_STATUS": self._block_code_status,
            "CHANNEL_CONTROLS_STATUS": self._channel_controls_status,
            "RECENT_TRANSACTIONS": self._recent_transactions,
            "REPAYMENT_APPORTIONMENT": self._repayment_apportionment,
            "DISPUTE_STATUS": self._dispute_status,
            "WAIVER_HISTORY": self._waiver_history,
            "ACCOUNT_CLOSURE_READINESS": self._account_closure_readiness,
            "LOAN_QUOTE": self._loan_quote,
        }

    # -- answering ---------------------------------------------------------
    def answer(self, account_id: str, query_code: str, *,
               params: dict | None = None, asked_by: str = "crm.agent") -> dict:
        entry = catalogue.BY_CODE.get(query_code)
        if not entry:
            raise NotFound("unknown query type", details={"query_code": query_code})
        if entry.category != "QUERY":
            raise ValidationFailed("that catalogue entry is not a query",
                                   details={"query_code": query_code})
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})

        params = params or {}
        missing = [p for p in entry.params if p not in params]
        if missing:
            raise ValidationFailed("query is missing required parameters",
                                   details={"missing": missing})

        handler = self.handlers.get(query_code)
        if not handler:
            raise NotFound("no handler for this query type",
                           details={"query_code": query_code})
        result = handler(account, params)

        request = self.log(account, entry, result, asked_by=asked_by)
        return {"query_code": query_code, "query_name": entry.name,
                "answered": True, "result": result,
                "service_request_id": request.service_request_id}

    def log(self, account: Account, entry, result: dict, *, asked_by: str
            ) -> ServiceRequest:
        from cms.services.teams import TeamService
        now = datetime.now(timezone.utc)
        team = TeamService(self.session).team_by_code(account.client_id, entry.team)
        request = ServiceRequest(
            service_request_id=new("service_request"),
            account_id=account.account_id, customer_id=account.customer_id,
            service_request_category="QUERY", service_request_type=entry.code,
            catalogue_code=entry.code, workflow_type="STP",
            subject=entry.name, service_request_status="RESOLVED",
            resolution="ANSWERED", priority="LOW", channel="CRM",
            created_by=asked_by, resolved_by=asked_by, resolved_at=now,
            assigned_team_id=team.team_id if team else None,
            sla_due_at=now + timedelta(hours=entry.sla_hours),
            response_payload=result)
        self.session.add(request)
        self.session.flush()
        return request

    # -- handlers ----------------------------------------------------------
    def _outstanding_balance(self, account, params):
        balance = self.ledger.balance(account.account_id)
        return {"total_outstanding_paise": balance.total_outstanding_paise,
                "billed_outstanding_paise": balance.billed_outstanding_paise,
                "unbilled_outstanding_paise": balance.unbilled_outstanding_paise}

    def _billed_outstanding(self, account, params):
        return {"billed_outstanding_paise":
                self.ledger.balance(account.account_id).billed_outstanding_paise}

    def _unbilled_outstanding(self, account, params):
        return {"unbilled_outstanding_paise":
                self.ledger.balance(account.account_id).unbilled_outstanding_paise}

    def _total_amount_due(self, account, params):
        bill = self.billing.current(account.account_id)
        if not bill:
            return {"bill": None, "total_amount_due_paise": 0}
        return {"bill_id": bill.bill_id, "bill_number": bill.bill_number,
                "total_amount_due_paise": bill.total_amount_due_paise,
                "payment_due_date": bill.payment_due_date.isoformat()}

    def _minimum_due(self, account, params):
        bill = self.billing.current(account.account_id)
        if not bill:
            return {"bill": None, "minimum_amount_due_paise": 0}
        return {"bill_id": bill.bill_id,
                "minimum_amount_due_paise": bill.minimum_amount_due_paise,
                "payment_due_date": bill.payment_due_date.isoformat()}

    def _payment_due_date(self, account, params):
        bill = self.billing.current(account.account_id)
        return {"payment_due_date": bill.payment_due_date.isoformat()
                if bill else None,
                "bill_id": bill.bill_id if bill else None}

    def _available_limit(self, account, params):
        limits = self.limits.snapshot(account.account_id)
        return {"open_to_buy_paise": limits["open_to_buy_paise"],
                "total_paise": limits["total_paise"],
                "used_paise": limits["used_paise"],
                "holds_paise": limits["total_holds_paise"]}

    def _cash_limit(self, account, params):
        limits = self.limits.snapshot(account.account_id)
        return {"cash_total_paise": limits["cash_total_paise"],
                "cash_used_paise": limits["cash_used_paise"],
                "cash_open_to_buy_paise": limits["cash_open_to_buy_paise"]}

    def _last_payment(self, account, params):
        return {"last_payment_date": account.last_payment_date.isoformat()
                if account.last_payment_date else None,
                "last_payment_paise": account.last_payment_paise}

    def _transaction_details(self, account, params):
        ref = params.get("transaction_ref")
        entry = self.session.scalar(
            select(LedgerEntry).where(LedgerEntry.account_id == account.account_id,
                                      LedgerEntry.entry_id == ref))
        if not entry:
            raise NotFound("transaction not found", details={"transaction_ref": ref})
        return {"entry_id": entry.entry_id,
                "posted_at": entry.posted_at.isoformat() if entry.posted_at else None,
                "type": entry.transaction_type, "code": entry.transaction_code,
                "direction": entry.entry_direction,
                "amount_paise": entry.transaction_amount_paise,
                "narrative": entry.narrative}

    def _statement_details(self, account, params):
        bill = self.billing.get(params["bill_id"])
        if bill.account_id != account.account_id:
            raise NotFound("bill not found on this account")
        return {"bill_id": bill.bill_id, "bill_number": bill.bill_number,
                "statement_date": bill.statement_date.isoformat(),
                "total_amount_due_paise": bill.total_amount_due_paise,
                "minimum_amount_due_paise": bill.minimum_amount_due_paise,
                "amount_paid_paise": bill.amount_paid_paise,
                "statement_pdf_url": f"/api/cms/v1/bills/{bill.bill_id}/statement.pdf"}

    def _emi_schedule(self, account, params):
        loans = self.loans.list_loans(account.account_id)
        active = [l for l in loans if l.loan_status in ("OPEN", "ACTIVE")]
        if not active:
            return {"loans": []}
        loan = active[0]
        return {"loan_id": loan.loan_id,
                "installments": [{"no": i.installment_no,
                                  "due_date": i.due_date.isoformat(),
                                  "total_paise": i.total_paise,
                                  "status": i.installment_status}
                                 for i in self.loans.schedule(loan.loan_id)]}

    def _loan_outstanding(self, account, params):
        loans = self.loans.list_loans(account.account_id)
        return {"loans": [{"loan_id": l.loan_id, "status": l.loan_status,
                           "outstanding_principal_paise": l.outstanding_principal_paise}
                          for l in loans],
                "total_paise": sum(l.outstanding_principal_paise for l in loans)}

    def _loan_eligibility(self, account, params):
        facts = self.loans._eligibility_facts(account, int(params["amount_paise"]),
                                              int(params["tenure_months"]))
        policy = self.loans.loan_policy(account.program_id)
        result = self.loans.policies.check(policy, facts)
        return {"eligible": result.passed, "failures": result.failures,
                "policy_code": policy.policy_code,
                "facts": {k: str(v) for k, v in result.facts_used.items()}}

    def _card_status(self, account, params):
        cards = list(self.session.scalars(
            select(Card).where(Card.account_id == account.account_id)))
        return {"cards": [{"card_id": c.card_id, "last_four": c.card_last_four_digits,
                           "status": c.card_status, "network": c.card_network}
                          for c in cards]}

    def _delinquency_status(self, account, params):
        record = self.delinquency.get(account.account_id)
        if not record:
            return {"dpd": 0, "bucket": "CURRENT"}
        return {"dpd": record.dpd, "bucket": record.bucket,
                "overdue_paise": record.overdue_amount_paise}

    def _fee_explanation(self, account, params):
        charges = self.fees.list(account.account_id)
        return {"charges": [{"fee_charge_id": c.fee_charge_id, "type": c.fee_type,
                             "amount_paise": c.fee_amount_paise,
                             "gst_paise": c.gst_paise,
                             "total_paise": c.total_amount_paise,
                             "created_at": c.created_at.isoformat()}
                            for c in charges]}

    def _ticket_status(self, account, params):
        rows = list(self.session.scalars(
            select(ServiceRequest).where(ServiceRequest.account_id == account.account_id)
            .order_by(ServiceRequest.created_at.desc()).limit(20)))
        return {"requests": [{"id": r.service_request_id, "type": r.service_request_type,
                              "status": r.service_request_status,
                              "resolution": r.resolution} for r in rows]}

    def _surplus_balance(self, account, params):
        from cms.models import BeneficiaryBankAccount, Customer

        surplus_paise = self.ledger.surplus(account.account_id)
        cust = self.session.get(Customer, account.customer_id)
        bens = []
        if cust:
            rows = list(self.session.scalars(
                select(BeneficiaryBankAccount).where(
                    BeneficiaryBankAccount.relationship_id == cust.relationship_id,
                    BeneficiaryBankAccount.status == "ACTIVE")))
            bens = [{"beneficiary_id": b.beneficiary_id,
                     "bank_name": b.bank_name,
                     "account_number_masked": b.account_number_masked,
                     "ifsc_code": b.ifsc_code} for b in rows]
        return {"surplus_paise": surplus_paise, "beneficiaries": bens}

    def _billing_cycle_info(self, account, params):
        from cms.models import Program
        from cms.services.cycles import CycleService

        prog = self.session.get(Program, account.program_id)
        cycle = CycleService(self.session).current(account)
        return {
            "cycle_id": cycle.billing_cycle_id if cycle else None,
            "period_start": cycle.period_start.isoformat() if cycle else None,
            "period_end": cycle.period_end.isoformat() if cycle else None,
            "statement_date": cycle.period_end.isoformat() if cycle else None,
            "interest_free_days": prog.interest_free_days if prog else 0,
            "grace_days": prog.grace_days if prog else 0,
            "default_bill_type": prog.default_bill_type if prog else None,
        }

    def _block_code_status(self, account, params):
        from cms.services.blockcodes import BlockCodeService

        return BlockCodeService(self.session).effective(account.account_id)

    def _channel_controls_status(self, account, params):
        from cms.services.channel_limits import ChannelLimitService

        svc = ChannelLimitService(self.session)
        svc.ensure_defaults(account.account_id)
        return svc.snapshot(account.account_id)

    def _recent_transactions(self, account, params):
        from cms.models import Authorisation

        limit = int(params.get("limit") or 15)
        entries = list(self.session.scalars(
            select(LedgerEntry).where(LedgerEntry.account_id == account.account_id)
            .order_by(LedgerEntry.posted_at.desc()).limit(limit)))
        holds = list(self.session.scalars(
            select(Authorisation).where(
                Authorisation.account_id == account.account_id,
                Authorisation.authorisation_status == "AUTHORISED")
            .order_by(Authorisation.created_at.desc()).limit(10)))
        return {
            "postings": [{"entry_id": e.entry_id,
                          "transaction_code": e.transaction_code,
                          "ledger_code": e.ledger_code,
                          "direction": e.entry_direction,
                          "amount_paise": e.transaction_amount_paise,
                          "date": e.transaction_date.isoformat(),
                          "merchant_name": e.merchant_name,
                          "narrative": e.narrative} for e in entries],
            "pending_authorisations": [{"authorisation_id": a.authorisation_id,
                                        "amount_paise": a.authorisation_amount_paise,
                                        "channel": getattr(a, "transaction_channel", None),
                                        "merchant_name": a.merchant_name} for a in holds],
        }

    def _repayment_apportionment(self, account, params):
        from cms.models import RepaymentApportionment

        rows = list(self.session.scalars(
            select(RepaymentApportionment).where(
                RepaymentApportionment.account_id == account.account_id)
            .order_by(RepaymentApportionment.created_at.desc()).limit(25)))
        return {
            "applications": [{"apportionment_id": r.apportionment_id,
                              "bill_id": r.bill_id,
                              "component": r.component,
                              "ledger_code": r.ledger_code,
                              "amount_paise": r.amount_paise,
                              "strategy": r.strategy} for r in rows],
            "count": len(rows),
        }

    def _dispute_status(self, account, params):
        from cms.models import Dispute

        rows = list(self.session.scalars(
            select(Dispute).where(Dispute.account_id == account.account_id)
            .order_by(Dispute.created_at.desc()).limit(20)))
        return {
            "disputes": [{"dispute_id": d.dispute_id,
                          "stage": d.stage,
                          "amount_paise": d.amount_paise,
                          "provisional_credit_paise": d.provisional_credit_paise,
                          "reason": d.reason} for d in rows],
            "count": len(rows),
        }

    def _waiver_history(self, account, params):
        from cms.models import Waiver

        rows = list(self.session.scalars(
            select(Waiver).where(Waiver.account_id == account.account_id)
            .order_by(Waiver.created_at.desc()).limit(20)))
        return {
            "waivers": [{"waiver_id": w.waiver_id,
                         "waiver_type": w.waiver_type,
                         "policy_code": w.policy_code,
                         "waived_amount_paise": w.waived_amount_paise,
                         "gst_paise": w.gst_paise,
                         "reason": w.waiver_reason} for w in rows],
            "count": len(rows),
        }

    def _account_closure_readiness(self, account, params):
        from cms.services.accounts import AccountService

        blockers = AccountService(self.session).closure_blockers(account.account_id)
        return {
            "account_status": account.account_status,
            "account_lifecycle": account.account_lifecycle,
            "ready_to_close": len(blockers) == 0,
            "blockers": blockers,
        }

    def _loan_quote(self, account, params):
        entry_ids = params.get("entry_ids") or []
        if isinstance(entry_ids, str):
            entry_ids = [x.strip() for x in entry_ids.split(",") if x.strip()]
        quote = self.loans.quote_conversion(
            account.account_id,
            entry_ids=list(entry_ids),
            tenure_months=int(params["tenure_months"]),
        )
        return {
            "quote_id": quote.quote_id,
            "amount_paise": quote.amount_paise,
            "expires_at": quote.expires_at.isoformat() if quote.expires_at else None,
            **(quote.payload or {}),
        }
