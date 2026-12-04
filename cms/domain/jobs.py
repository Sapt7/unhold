"""The batch catalogue.

Two tables describe the schedule:

* ``JobDefinition`` - the nine jobs, each pinned to a phase. The phase is a
  property of the job, not of the schedule: financial charge accrual always runs
  at end of day, DPD never does.
* ``JobSequence`` - for each day type, the ordered list. Sequence numbers are
  unique within a day type, so the lists below are exactly what the bank runs.

Day types are mutually exclusive per business date; ``cms/services/daytypes.py``
resolves which one applies.
"""
from __future__ import annotations

from dataclasses import dataclass

from cms.domain.enums import DayType, JobPhase

EOD = JobPhase.END_OF_DAY.value
SOD = JobPhase.START_OF_DAY.value

SNAPSHOT = "EOD_SNAPSHOT_BALANCES"
FC_ACCRUAL = "FINANCIAL_CHARGE_ACCRUAL"
FC_LIQUIDATION = "FINANCIAL_CHARGE_LIQUIDATION"
BILL_GENERATION = "BILL_GENERATION"
DPD_COUNTER = "DPD_COUNTER_UPDATE"
DPD_BUCKET = "DPD_BUCKET_BALANCE_UPDATE"
LPC_ACCRUAL = "LATE_PAYMENT_CHARGE_ACCRUAL"
LPC_LIQUIDATION = "LATE_PAYMENT_CHARGE_LIQUIDATION"
SURPLUS_SCAN = "SURPLUS_REFUND_SCAN"


@dataclass(frozen=True)
class JobDef:
    code: str
    name: str
    phase: str
    description: str


JOB_DEFINITIONS: tuple[JobDef, ...] = (
    JobDef(SNAPSHOT, "End of the day snapshot balances", EOD,
           "Freeze outstanding, billed/unbilled and every sub-ledger balance per account."),
    JobDef(FC_ACCRUAL, "Financial charge accrual", EOD,
           "Accrue one day of finance charge on the revolving principal."),
    JobDef(FC_LIQUIDATION, "Financial charge liquidation", EOD,
           "Post accrued finance charges and their GST to the ledger at cycle end."),
    JobDef(BILL_GENERATION, "Bill generation", EOD,
           "Generate statements for accounts whose cycle ends on this date."),
    JobDef(DPD_COUNTER, "DPD counter update", SOD,
           "Recompute days past due from unpaid due dates."),
    JobDef(DPD_BUCKET, "DPD bucket balance update", SOD,
           "Move the account into its DPD bucket and sync progressive block codes."),
    JobDef(LPC_ACCRUAL, "Late payment charge accrual", SOD,
           "Accrue a late payment charge on bills that missed their due date."),
    JobDef(LPC_LIQUIDATION, "Late payment charge liquidation", SOD,
           "Post accrued late payment charges and GST once the grace period expires."),
    JobDef(SURPLUS_SCAN, "Surplus refund call scan", SOD,
           "Queue an outbound bank-details call for every surplus unused past the program's "
           "CAMPAIGN_SURPLUS_REFUND ageing threshold."),
)

#: (day type, sequence, job code). The phase comes from the definition above.
SCHEDULE: dict[str, tuple[tuple[int, str], ...]] = {
    DayType.NORMAL.value: (
        (1, SNAPSHOT),
        (2, FC_ACCRUAL),
        (3, DPD_COUNTER),
        (4, DPD_BUCKET),
        (5, SURPLUS_SCAN),
    ),
    DayType.BILLING_CYCLE_END.value: (
        (1, SNAPSHOT),
        (2, FC_ACCRUAL),
        (3, FC_LIQUIDATION),
        (4, BILL_GENERATION),
        (5, DPD_COUNTER),
        (6, DPD_BUCKET),
        (7, SURPLUS_SCAN),
    ),
    DayType.PAYMENT_DUE_DATE.value: (
        (1, SNAPSHOT),
        (2, FC_ACCRUAL),
        (3, DPD_COUNTER),
        (4, DPD_BUCKET),
        (5, LPC_ACCRUAL),
        (6, SURPLUS_SCAN),
    ),
    DayType.REAL_DUE_DATE.value: (
        (1, SNAPSHOT),
        (2, FC_ACCRUAL),
        (3, DPD_COUNTER),
        (4, DPD_BUCKET),
        (5, LPC_LIQUIDATION),
        (6, SURPLUS_SCAN),
    ),
}

BY_CODE: dict[str, JobDef] = {job.code: job for job in JOB_DEFINITIONS}
