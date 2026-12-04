"""Chargebacks, with a ledger footprint.

A chargeback is raised **against a transaction** and posts a *Dispute Adjustment
Credit* to the main ledger: a mapped refund of that transaction, crediting the
receivable and debiting merchant payable.

The amount splits by how much of the transaction was still owed:

* the **unpaid** part moves availability into ``Dispute Hold``;
* the **paid** part becomes a credit balance held in ``Surplus Hold``.

A chargeback walks through ``CHARGEBACK -> REPRESENTMENT -> PRE_ARBITRATION ->
ARBITRATION``, and may be resolved partially at any stage.

**Merchant liable** - the holds are released: Dispute Hold returns to Open To Buy,
Surplus Hold becomes spendable Surplus.

**Customer liable** - the debit is put back as a *Dispute Hold Credit Reversal*,
and any part that was held as Surplus is settled by a *Surplus Hold Adjustment
Credit* funded from the customer's surplus, so the money the bank was holding pays
the reinstated charge.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cms.core.errors import Conflict, IllegalState, NotFound
from cms.core.ids import new
from cms.core.money import pct_of
from cms.domain.chart import LedgerCode
from cms.domain.enums import LedgerEvent
from cms.models import Account, Bill, Dispute, LedgerEntry
from cms.services.ledger import LedgerService, Line
from cms.services.limits import LimitsService

STAGES = ("CHARGEBACK", "REPRESENTMENT", "PRE_ARBITRATION", "ARBITRATION")


class DisputeService:
    def __init__(self, session: Session):
        self.session = session
        self.ledger = LedgerService(session)
        self.limits = LimitsService(session)

    def get(self, dispute_id: str) -> Dispute:
        dispute = self.session.get(Dispute, dispute_id)
        if not dispute:
            raise NotFound("dispute not found", details={"dispute_id": dispute_id})
        return dispute

    def list(self, account_id: str, *, limit: int = 50) -> list[Dispute]:
        return list(self.session.scalars(
            select(Dispute).where(Dispute.account_id == account_id)
            .order_by(Dispute.opened_at.desc()).limit(limit)))

    # -- raising -----------------------------------------------------------
    def open(self, account_id: str, *, amount_paise: int, entry_id: str | None = None,
             stage: str = "CHARGEBACK", reason: str | None = None,
             paid_portion_paise: int | None = None,
             paid: bool | None = None,
             operation_id: str | None = None) -> Dispute:
        account = self.session.get(Account, account_id)
        if not account:
            raise NotFound("account not found", details={"account_id": account_id})
        if amount_paise <= 0:
            raise Conflict("chargeback amount must be positive", code="INVALID_AMOUNT")
        if stage not in STAGES:
            raise Conflict("unknown chargeback stage", code="BAD_CHARGEBACK_STAGE",
                           details={"supported": list(STAGES)})

        entry = None
        if entry_id:
            entry = self.session.get(LedgerEntry, entry_id)
            if not entry:
                raise NotFound("transaction entry not found",
                               details={"entry_id": entry_id})
            if entry.account_id != account_id:
                raise Conflict("transaction belongs to another account",
                               code="CROSS_ACCOUNT_ENTRY")
            if entry.entry_direction != "D":
                raise Conflict("only debit transactions can be disputed",
                               code="ENTRY_NOT_DISPUTABLE")
            prior_disputed = int(self.session.scalar(
                select(func.coalesce(func.sum(Dispute.amount_paise), 0)).where(
                    Dispute.entry_id == entry_id,
                    Dispute.dispute_status != "CUSTOMER_LIABLE")) or 0)
            if prior_disputed + amount_paise > entry.transaction_amount_paise:
                raise Conflict("dispute amount exceeds remaining disputable transaction amount",
                               code="DISPUTE_EXCEEDS_TRANSACTION",
                               details={"transaction_amount_paise": entry.transaction_amount_paise,
                                        "already_disputed_paise": prior_disputed,
                                        "requested_paise": amount_paise})

        # How much of the transaction had already been paid decides the split.
        if paid_portion_paise is not None:
            paid_amount = paid_portion_paise
        elif paid is not None:
            paid_amount = amount_paise if paid else 0
        else:
            paid_amount = self._paid_portion(amount_paise, entry)
        paid_amount = max(0, min(amount_paise, paid_amount))
        paid = paid_amount
        unpaid = amount_paise - paid

        dispute = Dispute(
            dispute_id=new("dispute"), account_id=account_id,
            entry_id=entry_id, bill_id=entry.bill_id if entry else None,
            amount_paise=amount_paise, transaction_paid=paid > 0,
            unpaid_portion_paise=unpaid, paid_portion_paise=paid,
            stage=stage, dispute_status="OPEN", reason=reason,
            hold_kind="SURPLUS" if paid else "DISPUTE")
        self.session.add(dispute)
        self.session.flush()

        # The ledger effect: a mapped refund of the original transaction.
        voucher = self.ledger.post_voucher(
            account=account, event_type=LedgerEvent.SETTLEMENT_REFUND.value,
            lines=[Line(LedgerCode.PRINCIPAL.value, "C", amount_paise,
                        component="PURCHASE"),
                   Line(LedgerCode.MERCHANT_PAYABLE.value, "D", amount_paise,
                        component="PURCHASE")],
            narrative=f"dispute adjustment credit for {entry_id or 'transaction'}",
            source_type="DISPUTE", source_id=dispute.dispute_id,
            operation_id=operation_id)
        dispute.adjustment_voucher_id = voucher.voucher_id
        # If the credit pushed receivables negative (e.g. paid portion), sweep to SURPLUS
        # so the ledger never holds a negative receivable and SURPLUS is funded.
        self.ledger.move_excess_to_surplus(
            account=account, reason=f"dispute {dispute.dispute_id} credit",
            operation_id=operation_id)

        # Availability: the unpaid part is released from Used and held; the paid
        # part becomes held surplus.
        if unpaid:
            self.limits.release_used(account_id, unpaid)
            self.limits.raise_dispute(account_id, unpaid, paid=False,
                                      dispute_id=dispute.dispute_id)
        if paid:
            self.limits.raise_dispute(account_id, paid, paid=True,
                                      dispute_id=dispute.dispute_id)
        self.session.flush()
        # The program's dispute-form campaign calls the customer to complete the form.
        from cms.services.campaigns import CampaignService
        CampaignService(self.session).queue_dispute_form(dispute)
        return dispute

    def submit_form(self, dispute_id: str, *, reason_code: str, description: str,
                    submitted_by: str, card_in_possession: bool | None = None,
                    merchant_contacted: bool | None = None,
                    merchant_contact_date=None, expected_amount_paise: int | None = None,
                    submitted_via: str = "CRM", voice_session_id: str | None = None,
                    task_id: str | None = None):
        from cms.models import DisputeForm, OutboundCampaignTask
        from cms.services.policy import PolicyEngine

        dispute = self.get(dispute_id)
        if dispute.dispute_status != "OPEN":
            raise Conflict("the dispute is already resolved", code="DISPUTE_ALREADY_RESOLVED")
        account = self.session.get(Account, dispute.account_id)
        pol = PolicyEngine(self.session).optional(account.program_id, "CAMPAIGN_DISPUTE_FORM",
                                                  category="CAMPAIGN")
        allowed = [str(c).upper() for c in ((pol.rules or {}).get("reason_codes") or [])] if pol else []
        code = str(reason_code or "").upper()
        if allowed and code not in allowed:
            raise Conflict("unknown dispute reason", code="BAD_DISPUTE_REASON",
                           details={"reason_code": code, "allowed": allowed})
        if not (description or "").strip():
            raise Conflict("a description is required", code="DESCRIPTION_REQUIRED")
        if expected_amount_paise is not None and not (0 < int(expected_amount_paise) <= dispute.amount_paise):
            raise Conflict("the disputed amount must be within the dispute",
                           code="INVALID_AMOUNT",
                           details={"dispute_amount_paise": dispute.amount_paise})
        if self.session.scalar(select(DisputeForm).where(DisputeForm.dispute_id == dispute_id)):
            raise Conflict("a form has already been submitted for this dispute",
                           code="FORM_ALREADY_SUBMITTED")
        form = DisputeForm(
            dispute_form_id=new("dispute_form"), dispute_id=dispute_id,
            account_id=dispute.account_id, reason_code=code,
            description=description.strip()[:1000],
            card_in_possession=card_in_possession, merchant_contacted=merchant_contacted,
            merchant_contact_date=merchant_contact_date,
            expected_amount_paise=int(expected_amount_paise) if expected_amount_paise else None,
            submitted_via=submitted_via, submitted_by=submitted_by,
            voice_session_id=voice_session_id, task_id=task_id)
        self.session.add(form)
        for task in self.session.scalars(select(OutboundCampaignTask).where(
                OutboundCampaignTask.reference_type == "DISPUTE",
                OutboundCampaignTask.reference_id == dispute_id,
                OutboundCampaignTask.status.in_(["QUEUED", "IN_PROGRESS", "NO_ANSWER"]))):
            task.status = "FORM_SUBMITTED"
            task.outcome_summary = f"Dispute form submitted ({code}) via {submitted_via}"
            if voice_session_id:
                task.voice_session_id = voice_session_id
        self.session.flush()
        return form

    def _paid_portion(self, amount: int, entry: LedgerEntry | None) -> int:
        """Pro-rata by how much of the bill containing the transaction was paid."""
        if not entry or not entry.bill_id:
            return 0
        bill = self.session.get(Bill, entry.bill_id)
        if not bill or bill.total_amount_due_paise <= 0:
            return 0
        paid_ratio = min(1.0, bill.amount_paid_paise / bill.total_amount_due_paise)
        return int(amount * paid_ratio)

    def provisional_credit(self, dispute_id: str,
                           *, amount_paise: int | None = None) -> Dispute:
        """Temporary credit: the corresponding hold comes down."""
        dispute = self.get(dispute_id)
        if dispute.dispute_status != "OPEN":
            raise IllegalState("only an open dispute can be provisionally credited",
                               details={"dispute_status": dispute.dispute_status})
        remaining = dispute.amount_paise - dispute.provisional_credit_paise
        amount = amount_paise if amount_paise is not None else remaining
        if amount <= 0 or amount > remaining:
            raise Conflict("provisional credit must be positive and within the dispute",
                           code="INVALID_AMOUNT",
                           details={"remaining_paise": remaining,
                                    "requested_paise": amount})
        if dispute.paid_portion_paise and dispute.unpaid_portion_paise:
            paid_part = amount * dispute.paid_portion_paise // dispute.amount_paise
        elif dispute.paid_portion_paise:
            paid_part = amount
        else:
            paid_part = 0
        self.limits.provisional_credit(dispute.account_id, amount - paid_part,
                                       paid=False)
        if paid_part:
            self.limits.provisional_credit(dispute.account_id, paid_part, paid=True)
        dispute.provisional_credit_paise += amount
        self.session.flush()
        return dispute

    # -- lifecycle ---------------------------------------------------------
    def advance(self, dispute_id: str, *, stage: str | None = None) -> Dispute:
        dispute = self.get(dispute_id)
        if dispute.dispute_status != "OPEN":
            raise IllegalState("only an open chargeback can move stage",
                               details={"dispute_status": dispute.dispute_status})
        current = STAGES.index(dispute.stage)
        target = stage or (STAGES[current + 1] if current + 1 < len(STAGES) else None)
        if not target or target not in STAGES:
            raise Conflict("chargeback is already at its final stage",
                           code="CHARGEBACK_FINAL_STAGE")
        if STAGES.index(target) <= current:
            raise Conflict("chargeback stages only move forward",
                           code="BAD_CHARGEBACK_STAGE")
        dispute.stage = target
        self.session.flush()
        return dispute

    def resolve(self, dispute_id: str, *, merchant_liable: bool,
                amount_paise: int | None = None, reason: str | None = None,
                operation_id: str | None = None) -> dict:
        dispute = self.get(dispute_id)
        if dispute.dispute_status != "OPEN":
            raise Conflict("dispute is already resolved",
                           code="DISPUTE_ALREADY_RESOLVED")

        outstanding = dispute.amount_paise - dispute.resolved_paise
        amount = amount_paise if amount_paise is not None else outstanding
        if amount <= 0 or amount > outstanding:
            raise Conflict("resolution must be positive and within the chargeback",
                           code="INVALID_RESOLUTION_AMOUNT",
                           details={"remaining_paise": outstanding,
                                    "requested_paise": amount})

        # Split this resolution across the two holds proportionally (half-up).
        if amount == outstanding:
            # Final resolution: take exact remaining hold proportions so zero paise strand.
            prior_paid = pct_of(dispute.paid_portion_paise, dispute.resolved_paise,
                                dispute.amount_paise) if dispute.amount_paise else 0
            paid_part = max(0, min(amount, dispute.paid_portion_paise - prior_paid))
        elif dispute.amount_paise:
            paid_part = pct_of(dispute.paid_portion_paise, amount, dispute.amount_paise)
        else:
            paid_part = 0
        unpaid_part = amount - paid_part

        account = self.session.get(Account, dispute.account_id)
        result = self.limits.resolve_dispute(
            dispute.account_id, unpaid_part, paid=False, merchant_liable=merchant_liable)
        surplus_result = self.limits.resolve_dispute(
            dispute.account_id, paid_part, paid=True, merchant_liable=merchant_liable)

        vouchers: list[str] = []
        if not merchant_liable:
            # Customer liable: put the debit back on the ledger, then settle the
            # paid part out of the customer's surplus (if funded).
            if unpaid_part:
                voucher = self.ledger.post_voucher(
                    account=account, event_type=LedgerEvent.SETTLEMENT_REFUND.value,
                    lines=[Line(LedgerCode.PRINCIPAL.value, "D", unpaid_part,
                                component="PURCHASE"),
                           Line(LedgerCode.MERCHANT_PAYABLE.value, "C", unpaid_part,
                                component="PURCHASE")],
                    narrative="dispute hold credit reversal",
                    source_type="DISPUTE", source_id=dispute.dispute_id,
                    operation_id=operation_id)
                vouchers.append(voucher.voucher_id)
            if paid_part:
                voucher = self.ledger.post_voucher(
                    account=account, event_type=LedgerEvent.SURPLUS_TRANSFER.value,
                    lines=[Line(LedgerCode.PRINCIPAL.value, "D", paid_part,
                                component="PURCHASE"),
                           Line(LedgerCode.MERCHANT_PAYABLE.value, "C", paid_part,
                                component="PURCHASE")],
                    narrative="dispute hold credit reversal (paid portion)",
                    source_type="DISPUTE", source_id=dispute.dispute_id,
                    operation_id=operation_id)
                vouchers.append(voucher.voucher_id)
                available_surplus = self.ledger.surplus(account.account_id)
                settle_from_surplus = min(paid_part, available_surplus)
                if settle_from_surplus > 0:
                    adjustment = self.ledger.post_voucher(
                        account=account, event_type=LedgerEvent.SURPLUS_TRANSFER.value,
                        lines=[Line(LedgerCode.SURPLUS.value, "D", settle_from_surplus,
                                    component="SURPLUS"),
                               Line(LedgerCode.PRINCIPAL.value, "C", settle_from_surplus,
                                    component="PURCHASE")],
                        narrative="surplus hold adjustment credit",
                        source_type="DISPUTE", source_id=dispute.dispute_id,
                        operation_id=operation_id)
                    vouchers.append(adjustment.voucher_id)
                    self.limits.sync_surplus(account.account_id,
                                             self.ledger.surplus(account.account_id))

        dispute.resolved_paise += amount
        dispute.resolution_reason = reason
        if dispute.resolved_paise >= dispute.amount_paise:
            dispute.dispute_status = ("MERCHANT_LIABLE" if merchant_liable
                                      else "CUSTOMER_LIABLE")
            dispute.resolved_at = datetime.now(timezone.utc)
        self.session.flush()

        return {"dispute_id": dispute.dispute_id, "resolved_paise": amount,
                "paid_portion_paise": paid_part,
                "unpaid_portion_paise": unpaid_part,
                "status": dispute.dispute_status,
                "stage": dispute.stage,
                "merchant_liable": merchant_liable,
                "branch": result["branch"] if unpaid_part else surplus_result["branch"],
                "voucher_ids": vouchers,
                "open_to_buy_paise": self.limits.get(dispute.account_id).open_to_buy}
