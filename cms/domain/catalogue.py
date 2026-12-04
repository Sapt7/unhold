"""The catalogue of things a customer can ask for or complain about.

Each entry carries the workflow type (STP, NSTP or CONDITIONAL), the team that owns
it and its SLA. Adding a new query or request is a row, not a code change - as long
as a handler exists for it.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CatalogueEntry:
    code: str
    name: str
    category: str            # QUERY / REQUEST / COMPLAINT
    workflow: str            # STP / NSTP / CONDITIONAL
    team: str
    sla_hours: int = 48
    params: tuple[str, ...] = field(default_factory=tuple)
    description: str = ""


_QUERIES = (
    CatalogueEntry("OUTSTANDING_BALANCE", "Total outstanding", "QUERY", "STP",
                   "CARD_OPS", 4, description="Billed plus unbilled outstanding."),
    CatalogueEntry("BILLED_OUTSTANDING", "Billed outstanding", "QUERY", "STP",
                   "CARD_OPS", 4),
    CatalogueEntry("UNBILLED_OUTSTANDING", "Unbilled outstanding", "QUERY", "STP",
                   "CARD_OPS", 4),
    CatalogueEntry("TOTAL_AMOUNT_DUE", "Total amount due", "QUERY", "STP",
                   "CARD_OPS", 4),
    CatalogueEntry("MINIMUM_DUE", "Minimum amount due", "QUERY", "STP", "CARD_OPS", 4),
    CatalogueEntry("PAYMENT_DUE_DATE", "Payment due date", "QUERY", "STP",
                   "CARD_OPS", 4),
    CatalogueEntry("AVAILABLE_LIMIT", "Available credit limit", "QUERY", "STP",
                   "CARD_OPS", 4),
    CatalogueEntry("CASH_LIMIT", "Cash limit position", "QUERY", "STP", "CARD_OPS", 4),
    CatalogueEntry("LAST_PAYMENT", "Last payment", "QUERY", "STP", "CARD_OPS", 4),
    CatalogueEntry("TRANSACTION_DETAILS", "Transaction details", "QUERY", "STP",
                   "CARD_OPS", 8, params=("transaction_ref",)),
    CatalogueEntry("STATEMENT_DETAILS", "Statement details", "QUERY", "STP",
                   "CARD_OPS", 8, params=("bill_id",)),
    CatalogueEntry("EMI_SCHEDULE", "EMI schedule", "QUERY", "STP", "LOAN_OPS", 8),
    CatalogueEntry("LOAN_OUTSTANDING", "Loan outstanding", "QUERY", "STP",
                   "LOAN_OPS", 8),
    CatalogueEntry("LOAN_ELIGIBILITY", "Loan eligibility", "QUERY", "STP",
                   "LOAN_OPS", 8, params=("amount_paise", "tenure_months")),
    CatalogueEntry("CARD_STATUS", "Card status", "QUERY", "STP", "CARD_OPS", 4),
    CatalogueEntry("DELINQUENCY_STATUS", "Delinquency status", "QUERY", "STP",
                   "COLLECTIONS", 8),
    CatalogueEntry("FEE_EXPLANATION", "Fee or charge explanation", "QUERY", "STP",
                   "CARD_OPS", 8),
    CatalogueEntry("TICKET_STATUS", "Existing request status", "QUERY", "STP",
                   "CARD_OPS", 4),
    CatalogueEntry("SURPLUS_BALANCE", "Refundable surplus balance & beneficiaries", "QUERY", "STP",
                   "CARD_OPS", 4, description="Current refundable surplus balance and linked bank accounts."),
    CatalogueEntry("BILLING_CYCLE_INFO", "Billing cycle & statement dates", "QUERY", "STP",
                   "CARD_OPS", 4, description="Current statement cycle dates, interest-free days, and grace period."),
    CatalogueEntry("BLOCK_CODE_STATUS", "Active block codes & restrictions", "QUERY", "STP",
                   "CARD_OPS", 4, description="Active account/card block codes and restricted functions."),
    CatalogueEntry("CHANNEL_CONTROLS_STATUS", "Channel toggles & spend caps", "QUERY", "STP",
                   "CARD_OPS", 4, description="Current POS, ECOM, Contactless, ATM, and UPI controls and limits."),
    CatalogueEntry("RECENT_TRANSACTIONS", "Recent postings & pending holds", "QUERY", "STP",
                   "CARD_OPS", 4, description="Latest posted ledger entries and open authorisation holds."),
    CatalogueEntry("REPAYMENT_APPORTIONMENT", "Repayment apportionment breakdown", "QUERY", "STP",
                   "CARD_OPS", 8, description="How repayments were allocated across taxes, fees, interest, and principal."),
    CatalogueEntry("DISPUTE_STATUS", "Chargeback & dispute status", "QUERY", "STP",
                   "DISPUTES", 8, description="Open and recent chargebacks, provisional credits, and resolution stages."),
    CatalogueEntry("WAIVER_HISTORY", "Fee & interest waiver history", "QUERY", "STP",
                   "CARD_OPS", 8, description="All fee, charge, and EMI interest waivers posted on the account."),
    CatalogueEntry("ACCOUNT_CLOSURE_READINESS", "Account closure readiness", "QUERY", "STP",
                   "CARD_OPS", 4, description="Checks outstanding balance, open loans, pending holds, and disputes blocking closure."),
    CatalogueEntry("LOAN_QUOTE", "EMI conversion quote", "QUERY", "STP",
                   "LOAN_OPS", 4, params=("entry_ids", "tenure_months"),
                   description="Calculates EMI schedule, APR, total interest, and processing fee before conversion."),
)

_REQUESTS = (
    CatalogueEntry("CARD_BLOCK", "Block card", "REQUEST", "STP", "CARD_OPS", 1,
                   params=("card_id", "reason")),
    CatalogueEntry("CARD_UNBLOCK", "Unblock card", "REQUEST", "NSTP", "CARD_OPS", 4,
                   params=("card_id", "reason")),
    CatalogueEntry("CARD_REPLACEMENT", "Replace card", "REQUEST", "NSTP",
                   "CARD_OPS", 48, params=("card_id", "reason")),
    CatalogueEntry("SUPPLEMENTARY_CARD", "Request supplementary card", "REQUEST", "NSTP",
                   "CARD_OPS", 48, params=("holder_name", "relationship", "reason")),
    CatalogueEntry("ADDON_CARD", "Request add-on card", "REQUEST", "NSTP",
                   "CARD_OPS", 48, params=("holder_name", "relationship", "reason")),
    CatalogueEntry("FEE_WAIVER", "Waive a fee or charge", "REQUEST", "NSTP",
                   "CARD_OPS", 24, params=("fee_charge_id", "reason")),
    CatalogueEntry("INTEREST_WAIVER", "Waive EMI interest", "REQUEST", "NSTP",
                   "LOAN_OPS", 24, params=("entry_id", "reason")),
    CatalogueEntry("LIMIT_INCREASE", "Increase credit limit", "REQUEST", "NSTP",
                   "CARD_OPS", 48, params=("requested_limit_paise", "reason")),
    CatalogueEntry("ACCOUNT_CLOSURE", "Close account", "REQUEST", "NSTP",
                   "CARD_OPS", 48, params=("reason",)),
    CatalogueEntry("LOAN_CONVERSION", "Convert purchases to EMI", "REQUEST", "STP",
                   "LOAN_OPS", 1, params=("entry_ids", "tenure_months")),
    CatalogueEntry("LOAN_FORECLOSURE", "Foreclose a loan", "REQUEST", "STP",
                   "LOAN_OPS", 1, params=("loan_id",)),
    CatalogueEntry("LOAN_CANCELLATION", "Cancel a loan", "REQUEST", "NSTP",
                   "LOAN_OPS", 24, params=("loan_id", "reason")),
    CatalogueEntry("CHANNEL_LIMIT_SET", "Set channel limit", "REQUEST", "NSTP",
                   "CARD_OPS", 4, params=("channel", "per_transaction_paise",
                                          "daily_paise", "reason")),
    CatalogueEntry("CHANNEL_LIMIT_UPDATE", "Change channel access and caps",
                   "REQUEST", "NSTP", "CARD_OPS", 2,
                   params=("channel", "enabled", "per_transaction_paise",
                           "daily_paise", "reason")),
    CatalogueEntry("CHANNEL_LIMIT_TOGGLE", "Switch a channel on or off", "REQUEST",
                   "STP", "CARD_OPS", 1, params=("channel", "enabled", "reason")),
    CatalogueEntry("ADDRESS_CHANGE", "Change address", "REQUEST", "STP", "CARD_OPS", 24,
                   params=("line1", "city", "state", "pincode")),
    CatalogueEntry("SURPLUS_WITHDRAWAL", "Withdraw surplus to bank account", "REQUEST", "NSTP",
                   "CARD_OPS", 24, params=("beneficiary_id", "amount_paise", "reason")),
    CatalogueEntry("ONE_TIME_SETTLEMENT", "One-time settlement (OTS)", "REQUEST", "NSTP",
                   "COLLECTIONS", 72, params=("settlement_amount_paise", "waiver_amount_paise", "reason")),
    CatalogueEntry("LIMIT_DECREASE", "Decrease credit limit", "REQUEST", "STP",
                   "CARD_OPS", 4, params=("requested_limit_paise", "reason"),
                   description="Voluntary credit limit reduction, validated against current utilisation."),
    CatalogueEntry("CASH_LIMIT_ADJUSTMENT", "Adjust cash withdrawal limit", "REQUEST", "STP",
                   "CARD_OPS", 4, params=("requested_cash_limit_paise", "reason"),
                   description="Adjust cash advance limit up to allocated credit limit."),
    CatalogueEntry("CARD_PIN_RESET", "Send card PIN-set link", "REQUEST", "STP",
                   "CARD_OPS", 1, params=("card_id",),
                   description="Send a one-time PIN-set link to the registered mobile. "
                               "The PIN itself is never seen or stored."),
    CatalogueEntry("REWARDS_REDEMPTION", "Redeem reward points", "REQUEST", "STP",
                   "CARD_OPS", 4, params=("points",),
                   description="Redeem reward points as a statement credit."),
    CatalogueEntry("CARD_ACTIVATION", "Activate issued card", "REQUEST", "STP",
                   "CARD_OPS", 1, params=("card_id",),
                   description="Activate an issued physical or virtual card."),
    CatalogueEntry("ACCOUNT_TEMP_BLOCK", "Temporarily freeze account", "REQUEST", "STP",
                   "CARD_OPS", 1, params=("reason",),
                   description="Apply a temporary customer-requested block on the account."),
    CatalogueEntry("ACCOUNT_UNBLOCK", "Unblock temporarily frozen account", "REQUEST", "NSTP",
                   "CARD_OPS", 4, params=("reason",),
                   description="Remove a temporary account block (permanent blocks cannot be removed)."),
    CatalogueEntry("CONTACT_UPDATE", "Update mobile or email", "REQUEST", "STP",
                   "CARD_OPS", 4, params=("mobile", "email"),
                   description="Update registered contact mobile number or email address."),
    CatalogueEntry("DUPLICATE_STATEMENT", "Re-issue historical statement", "REQUEST", "STP",
                   "CARD_OPS", 4, params=("bill_id",),
                   description="Re-issue statement summary and downloadable PDF link for a past bill."),
    CatalogueEntry("UPI_HANDLE_TOGGLE", "Enable or disable UPI on credit", "REQUEST", "STP",
                   "CARD_OPS", 1, params=("enabled", "reason"),
                   description="Toggle UPI-on-Credit-Card / Credit Line handle status."),
    CatalogueEntry("NOC_CLOSURE_CERTIFICATE", "Issue No-Objection Certificate (NOC)", "REQUEST", "STP",
                   "CARD_OPS", 24, params=(),
                   description="Issue NOC / closure certificate for a closed account with zero outstanding."),
    CatalogueEntry("CARD_UPGRADE", "Upgrade card variant", "REQUEST", "NSTP",
                   "CARD_OPS", 48, params=("card_id", "target_variant", "reason"),
                   description="Move a card to the next variant on the program's upgrade path; "
                               "a new card is issued and the old one is replaced."),
    CatalogueEntry("DOMESTIC_INTL_USAGE", "Switch domestic or international usage",
                   "REQUEST", "STP", "CARD_OPS", 1,
                   params=("scope", "enabled", "card_id", "reason"),
                   description="Switch all domestic or all international channels (ATM, POS, "
                               "online, contactless) on or off for one card or every card."),
    CatalogueEntry("STATEMENT_RETRIGGER", "Re-send statement e-mail", "REQUEST", "STP",
                   "CARD_OPS", 1, params=("bill_id", "reason"),
                   description="Re-send a statement e-mail to the registered address; "
                               "defaults to the latest statement."),
    CatalogueEntry("BILLING_CYCLE_CHANGE", "Change billing cycle date", "REQUEST", "STP",
                   "CARD_OPS", 4, params=("preferred_cycle_day", "reason"),
                   description="Change the account's monthly statement billing cycle day (1-28) via STP."),
)

_COMPLAINTS = (
    CatalogueEntry("CHARGEBACK", "Raise a chargeback", "COMPLAINT", "NSTP",
                   "DISPUTES", 48, params=("entry_id", "amount_paise", "reason")),
    CatalogueEntry("FRAUD", "Report a fraudulent transaction", "COMPLAINT", "NSTP",
                   "DISPUTES", 4, params=("entry_id", "reason")),
    CatalogueEntry("INCORRECT_CHARGE", "Dispute a fee, charge or allocation",
                   "COMPLAINT", "NSTP", "CARD_OPS", 24,
                   params=("fee_charge_id", "reason")),
    CatalogueEntry("BUREAU_DISPUTE", "Dispute credit bureau reporting", "COMPLAINT",
                   "NSTP", "DISPUTES", 72, params=("period", "reason")),
    CatalogueEntry("SERVICE_QUALITY", "Service quality complaint", "COMPLAINT",
                   "NSTP", "SERVICE_QUALITY", 48, params=("reason",)),
    CatalogueEntry("UNRECOGNISED_AUTHORISATION", "Dispute pending authorisation hold",
                   "COMPLAINT", "NSTP", "DISPUTES", 12,
                   params=("authorisation_id", "reason"),
                   description="Dispute an unrecognised pending authorisation; releases hold on approval."),
    CatalogueEntry("PAYMENT_NOT_REFLECTED", "Repayment not reflected on account",
                   "COMPLAINT", "NSTP", "CARD_OPS", 24,
                   params=("amount_paise", "reference", "reason"),
                   description="Report a missing repayment; credits the account once ops verifies payment."),
    CatalogueEntry("EXCESS_INTEREST_CHARGED", "Dispute excess EMI interest billed",
                   "COMPLAINT", "NSTP", "LOAN_OPS", 24,
                   params=("entry_id", "amount_paise", "reason"),
                   description="Dispute billed EMI interest; waives disputed interest + GST on approval."),
    CatalogueEntry("BLOCK_CODE_DISPUTE", "Dispute applied block code",
                   "COMPLAINT", "NSTP", "CARD_OPS", 24,
                   params=("applied_block_code_id", "reason"),
                   description="Challenge a temporary restriction; removes temporary block code on approval."),
)

ENTRIES: tuple[CatalogueEntry, ...] = _QUERIES + _REQUESTS + _COMPLAINTS
BY_CODE: dict[str, CatalogueEntry] = {e.code: e for e in ENTRIES}

TEAMS = (
    ("CARD_OPS", "Card operations", "Cards, limits, fees and statements"),
    ("LOAN_OPS", "Loan operations", "EMI conversions, foreclosure, cancellation"),
    ("DISPUTES", "Disputes and chargebacks", "Chargebacks, fraud, bureau"),
    ("COLLECTIONS", "Collections", "Delinquency and recovery"),
    ("SERVICE_QUALITY", "Service quality", "Complaints about the service itself"),
)

USERS = (
    ("ops.one", "Operations One", "CARD_OPS"),
    ("ops.two", "Operations Two", "CARD_OPS"),
    ("loans.one", "Loan Officer", "LOAN_OPS"),
    ("disputes.one", "Disputes Officer", "DISPUTES"),
    ("collections.one", "Collections Officer", "COLLECTIONS"),
    ("quality.one", "Quality Officer", "SERVICE_QUALITY"),
)
