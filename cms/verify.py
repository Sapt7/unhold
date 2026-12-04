"""Ledger integrity check.

Run against the live database:  python -m cms.verify

Asserts the invariants that must hold for the books to be trustworthy. Intended
for a demo sanity check and as a template for a production reconciliation job.
"""
from __future__ import annotations

import sys

from sqlalchemy import func, select

from cms.core.db import session_scope
from cms.models import (Account, LedgerAccount, LedgerEntry, LedgerVoucher,
                        Settlement)
from cms.domain.chart import BY_CODE, RECEIVABLE_CODES
from cms.services.ledger import LedgerService


def main() -> int:
    failures: list[str] = []

    with session_scope() as session:
        vouchers = list(session.scalars(select(LedgerVoucher)))
        for voucher in vouchers:
            entries = list(session.scalars(
                select(LedgerEntry).where(LedgerEntry.voucher_id == voucher.voucher_id)))
            debit = sum(e.transaction_amount_paise for e in entries if e.entry_direction == "D")
            credit = sum(e.transaction_amount_paise for e in entries if e.entry_direction == "C")
            if debit != credit:
                failures.append(f"{voucher.voucher_id}: entries do not balance")
            if voucher.total_debit_paise != debit or voucher.total_credit_paise != credit:
                failures.append(f"{voucher.voucher_id}: header totals disagree with entries")
            for entry in entries:
                if entry.ledger_code not in BY_CODE:
                    failures.append(f"{entry.entry_id}: unknown ledger code")

        # Sub-ledger totals must equal the sum of their entries.
        accounts = list(session.scalars(select(Account)))
        for account in accounts:
            books = list(session.scalars(
                select(LedgerAccount).where(
                    LedgerAccount.account_id == account.account_id)))
            for book in books:
                debit = session.scalar(
                    select(func.coalesce(func.sum(LedgerEntry.transaction_amount_paise), 0)).where(
                        LedgerEntry.account_id == account.account_id,
                        LedgerEntry.ledger_code == book.ledger_code,
                        LedgerEntry.entry_direction == "D")) or 0
                credit = session.scalar(
                    select(func.coalesce(func.sum(LedgerEntry.transaction_amount_paise), 0)).where(
                        LedgerEntry.account_id == account.account_id,
                        LedgerEntry.ledger_code == book.ledger_code,
                        LedgerEntry.entry_direction == "C")) or 0
                if int(debit) != book.debit_total_paise or int(credit) != book.credit_total_paise:
                    failures.append(
                        f"{account.account_id}/{book.ledger_code}: book totals drift from entries")

        # Every settled authorisation must have a voucher.
        for settlement in session.scalars(select(Settlement)):
            if settlement.settlement_status == "POSTED" and not settlement.voucher_id:
                failures.append(f"{settlement.settlement_id}: posted without a voucher")

        # The due amount is the single source of outstanding: it must agree with
        # the balance service, entry by entry.
        for account in accounts:
            balance = LedgerService(session).balance(account.account_id)
            due_sum = session.scalar(
                select(func.coalesce(func.sum(LedgerEntry.due_amount_paise), 0)).where(
                    LedgerEntry.account_id == account.account_id))
            if int(due_sum) != balance.total_outstanding_paise:
                failures.append(
                    f"{account.account_id}: due sum {due_sum} != outstanding "
                    f"{balance.total_outstanding_paise}")
            # billed entries must be attached to a bill, and only to one cycle
            mismatched = session.scalar(
                select(func.count()).where(
                    LedgerEntry.account_id == account.account_id,
                    LedgerEntry.is_billed.is_(True),
                    LedgerEntry.billing_cycle_id.is_(None)))
            if mismatched:
                failures.append(
                    f"{account.account_id}: {mismatched} billed entries have no cycle")

        # Receivables must never run negative: credit belongs in SURPLUS.
        from cms.models import AccountLimits
        for account in accounts:
            net = LedgerService(session).receivable_balance(account.account_id)
            if net < 0:
                failures.append(
                    f"{account.account_id}: receivable is negative ({net}); "
                    "surplus was not swept")
            lim = session.scalar(
                select(AccountLimits).where(
                    AccountLimits.account_id == account.account_id))
            if lim:
                if min(lim.account_used_limit, lim.account_used_cash_limit,
                       lim.account_hold_authorisation, lim.account_hold_dispute,
                       lim.account_hold_surplus, lim.account_hold_emi) < 0:
                    failures.append(f"{account.account_id}: negative limit or hold bucket")
                ledger_surplus = LedgerService(session).surplus(account.account_id)
                if lim.account_surplus != ledger_surplus:
                    failures.append(
                        f"{account.account_id}: AccountLimits.account_surplus "
                        f"({lim.account_surplus}) != SURPLUS ledger ({ledger_surplus})")
                if (lim.total_holds == 0
                        and lim.account_used_limit <= lim.account_allocated_limit
                        and lim.account_used_limit + lim.open_to_buy != lim.account_allocated_limit):
                    failures.append(
                        f"{account.account_id}: used ({lim.account_used_limit}) + "
                        f"open_to_buy ({lim.open_to_buy}) != total ({lim.account_allocated_limit})")

        # Nothing may post to a receivable without being either billed or open.
        orphan = session.scalar(
            select(func.count()).where(LedgerEntry.ledger_code.in_(RECEIVABLE_CODES),
                                       LedgerEntry.is_billed.is_(True),
                                       LedgerEntry.bill_id.is_(None)))
        if orphan:
            failures.append(f"{orphan} receivable entries are billed but carry no bill")

        print(f"vouchers checked: {len(vouchers)}")
        cycles = session.scalar(select(func.count()).select_from(
            __import__("cms.models", fromlist=["BillingCycle"]).BillingCycle)) or 0
        print(f"billing cycles: {cycles}")
        print(f"accounts checked: {len(accounts)}")
        for account in accounts:
            balance = LedgerService(session).balance(account.account_id)
            print(f"  {account.account_id[:14]}… outstanding "
                  f"{balance.total_outstanding_paise / 100:,.2f} "
                  f"(billed {balance.billed_outstanding_paise / 100:,.2f}, "
                  f"held {balance.authorised_paise / 100:,.2f}, "
                  f"surplus {balance.surplus_paise / 100:,.2f})")

    if failures:
        print("\nFAILURES:")
        for failure in failures:
            print(" -", failure)
        return 1
    print("\nledger integrity: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
