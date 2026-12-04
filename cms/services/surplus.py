"""Surplus refunds: capturing where an aged credit balance should be paid out.

The outbound surplus agent (or a staff member working the same queue) records the
customer's bank account. That creates a beneficiary and a SURPLUS_WITHDRAWAL
request, which pays out only after the owning team approves it.
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

from cms.core.errors import Conflict, NotFound
from cms.core.ids import new
from cms.models import (Account, BeneficiaryBankAccount, Customer, OutboundCampaignTask)
from cms.services.ledger import LedgerService, record_operation
from cms.services.service_requests import ServiceRequestService

IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
ACCOUNT_RE = re.compile(r"^\d{9,18}$")
#: Statuses an outbound call can still be worked from.
OPEN_TASK_STATUSES = ("QUEUED", "IN_PROGRESS", "NO_ANSWER")
ACCOUNT_TYPES = ("SAVINGS", "CURRENT", "NRE", "NRO")
BANKS_BY_IFSC = {
    "HDFC": "HDFC Bank", "ICIC": "ICICI Bank", "SBIN": "State Bank of India",
    "UTIB": "Axis Bank", "KKBK": "Kotak Mahindra Bank", "PUNB": "Punjab National Bank",
    "BARB": "Bank of Baroda", "CNRB": "Canara Bank", "YESB": "Yes Bank",
    "INDB": "IndusInd Bank", "IDFB": "IDFC First Bank", "UBIN": "Union Bank of India",
}


def mask_account_number(number: str) -> str:
    return "X" * (len(number) - 4) + number[-4:]


class SurplusRefundService:
    def __init__(self, session: Session):
        self.session = session

    def validate(self, *, account_number: str, ifsc_code: str, account_type: str,
                 account_holder_name: str) -> tuple[str, str, str]:
        number = re.sub(r"[\s-]", "", str(account_number or ""))
        ifsc = str(ifsc_code or "").strip().upper()
        acct_type = str(account_type or "SAVINGS").strip().upper()
        if not ACCOUNT_RE.match(number):
            raise Conflict("bank account number must be 9 to 18 digits",
                           code="BAD_BANK_ACCOUNT_NUMBER")
        if not IFSC_RE.match(ifsc):
            raise Conflict("IFSC must be 4 letters, a zero, then 6 letters or digits",
                           code="BAD_IFSC", details={"ifsc_code": ifsc})
        if acct_type not in ACCOUNT_TYPES:
            raise Conflict("unknown bank account type", code="BAD_ACCOUNT_TYPE",
                           details={"supported": list(ACCOUNT_TYPES)})
        if len(str(account_holder_name or "").strip()) < 2:
            raise Conflict("account holder name is required", code="HOLDER_NAME_REQUIRED")
        return number, ifsc, acct_type

    def capture_from_call(self, task_id: str, *, account_holder_name: str, bank_name: str,
                          account_number: str, ifsc_code: str, account_type: str = "SAVINGS",
                          actor: str, voice_session_id: str | None = None) -> dict[str, Any]:
        task = self.session.get(OutboundCampaignTask, task_id)
        if not task or task.campaign_type != "SURPLUS_REFUND":
            raise NotFound("surplus refund task not found", details={"task_id": task_id})
        if task.status not in OPEN_TASK_STATUSES:
            raise Conflict("This call is already closed", code="TASK_CLOSED",
                           details={"status": task.status})
        number, ifsc, acct_type = self.validate(
            account_number=account_number, ifsc_code=ifsc_code, account_type=account_type,
            account_holder_name=account_holder_name)
        account = self.session.get(Account, task.account_id)
        customer = self.session.get(Customer, account.customer_id)
        surplus = LedgerService(self.session).surplus(account.account_id)
        if surplus <= 0:
            raise Conflict("the account no longer has a surplus", code="NO_SURPLUS")

        ben = BeneficiaryBankAccount(
            beneficiary_id=new("beneficiary"), relationship_id=customer.relationship_id,
            customer_id=customer.customer_id,
            account_holder_name=account_holder_name.strip()[:140],
            bank_name=(bank_name or "").strip() or BANKS_BY_IFSC.get(ifsc[:4], ifsc[:4]),
            account_number_masked=mask_account_number(number),
            account_number_last4=number[-4:], ifsc_code=ifsc, account_type=acct_type)
        self.session.add(ben)
        self.session.flush()
        sr = ServiceRequestService(self.session).create(
            account_id=account.account_id, catalogue_code="SURPLUS_WITHDRAWAL", actor=actor,
            description=f"Refund of aged surplus to {ben.bank_name} {ben.account_number_masked}",
            parameters={"beneficiary_id": ben.beneficiary_id, "amount_paise": surplus,
                        "reason": "Aged surplus refund captured on outbound call",
                        "task_id": task_id},
            channel="VOICE" if voice_session_id else "CRM")
        task.status = "BANK_DETAILS_CAPTURED"
        task.service_request_id = sr.service_request_id
        task.attempts = (task.attempts or 0) + 1
        task.outcome_summary = (f"Bank account {ben.account_number_masked} ({ifsc}) captured; "
                                f"refund request {sr.request_number or sr.service_request_id} "
                                f"for INR {surplus / 100:,.2f}")
        if voice_session_id:
            task.voice_session_id = voice_session_id
        record_operation(self.session, "SURPLUS_BENEFICIARY_CAPTURE", actor=actor,
                         account_id=account.account_id,
                         payload={"task_id": task_id, "beneficiary_id": ben.beneficiary_id,
                                  "ifsc_code": ifsc, "account_last4": number[-4:]},
                         result={"service_request_id": sr.service_request_id,
                                 "amount_paise": surplus})
        self.session.flush()
        return {"task_id": task_id, "task_status": task.status,
                "beneficiary_id": ben.beneficiary_id, "bank_name": ben.bank_name,
                "account_masked": ben.account_number_masked, "ifsc_code": ifsc,
                "service_request_id": sr.service_request_id,
                "request_number": sr.request_number,
                "request_status": sr.service_request_status,
                "amount_paise": surplus}

    def record_outcome(self, task_id: str, *, outcome: str, note: str | None, actor: str
                       ) -> OutboundCampaignTask:
        """A call that did not capture details: no answer, or the customer keeps the balance."""
        task = self.session.get(OutboundCampaignTask, task_id)
        if not task:
            raise NotFound("outbound task not found", details={"task_id": task_id})
        if task.status not in OPEN_TASK_STATUSES:
            # A captured or declined call is final; reopening it could raise a second refund.
            raise Conflict("This call is already closed", code="TASK_CLOSED",
                           details={"status": task.status})
        outcome = outcome.upper()
        if outcome not in ("NO_ANSWER", "DECLINED", "CALLBACK"):
            raise Conflict("outcome must be NO_ANSWER, DECLINED or CALLBACK",
                           code="BAD_OUTCOME")
        task.attempts = (task.attempts or 0) + 1
        task.status = "QUEUED" if outcome == "CALLBACK" else outcome
        task.outcome_summary = (note or outcome.replace("_", " ").title())[:400]
        record_operation(self.session, "OUTBOUND_CALL_OUTCOME", actor=actor,
                         account_id=task.account_id,
                         payload={"task_id": task_id, "outcome": outcome, "note": note})
        self.session.flush()
        return task
