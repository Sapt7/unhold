# Two-Engine Architecture: CMS Core + Unhold

**Status:** boundary contract — adopted. The CMS itself has since been built from the
Data-Warehouse entity specification rather than a separate engine file, so §6
("what I need from the engine file") is superseded; see
`03-cms-implementation.md` for what was actually implemented. The sections that
matter here — the division of authority, the governing principle in §2, and the
API surface in §3 — are the working contract and match the running service.

---

## 1. Decision

Two independently deployable services, not one modular monolith.

```
                 ┌──────────────────────────────────────────┐
   telephony ───▶│  UNHOLD  (system of record for work)     │
   browser  ◀─── │  voice · orchestration · policy ·        │
                 │  tickets · approvals · outbound · console│
                 └───────────────┬──────────────────────────┘
                                 │  HTTP/JSON, service cred
                                 │  + signed customer assertion
                                 │  + idempotency key
                 ┌───────────────▼──────────────────────────┐
                 │  CMS  (system of record for money)       │
                 │  accounts · cards · limits · ledger ·    │
                 │  billing · fees · interest · loans ·     │
                 │  delinquency · OTS · GL · block codes    │
                 └───────────────┬──────────────────────────┘
                                 │ events (out)
                                 ▼
                          Unhold outbound job / resume triggers
```

Why separate: the CMS already exists as a product line with its own consumers (CRM, switch, GL, bureau reporting). Unhold is additive. A single process would make Unhold's release cadence a CMS release, which is precisely the vendor-lock-in problem the CMS spec sets out to solve (p4).

**Division of authority**

| | Unhold | CMS |
|---|---|---|
| Owns | Service requests, calls, consents, approvals, outbound jobs, conversation | Accounts, cards, limits, ledger, bills, fees, interest, loans, GL, block codes |
| Source of truth for | *What work is outstanding and why* | *What money has moved and what is owed* |
| Never | Writes financial state directly | Decides what a customer may ask for, or converses |

---

## 2. The governing principle

> **The engine that enforces a rule owns the rule.**

Applied:
- Financial config (fee amounts, slab/percentage logic, interest rates, bill type, block-code action matrix, appropriation priority) → **CMS**, because it executes on it.
- Service-request config (catalogue, required parameters, processing mode, approval limits, duplicate rules) → **Unhold**, because it routes on it.
- Eligibility policies that need financial facts → **Unhold** evaluates, but the *guard facts* come from the CMS at validation time. Unhold must never cache a rate or a balance to make a decision.

This keeps one rule in exactly one place. A threshold duplicated across both engines is the bug that will produce "the console says eligible, the core says no".

---

## 3. What the CMS must expose

Grouped by nature. Every mutating call takes `Idempotency-Key`; every call carries a service credential plus a signed end-customer assertion (the CMS never receives a `customerId` from the model, and never trusts a caller-supplied approval flag).

### 3.1 Facts (read-only)

| Endpoint | Returns | Serves Unhold tool |
|---|---|---|
| `GET /customers/{ref}/accounts` | account list, status, programme | `get_customer_accounts` |
| `GET /accounts/{id}` | status, programme, portfolio stage | `get_account_details` |
| `GET /accounts/{id}/limits` | total, available, holds (itemised), sub-limits | available-limit query |
| `GET /accounts/{id}/bills/current` | TAD, MAD, due date, bill type, unbilled total | amount-due query |
| `GET /accounts/{id}/transactions` | posted entries + **authorisation holds marked distinctly** | transaction details |
| `GET /cards` / `GET /cards/{id}` | status, level, effective block codes w/ reason class | card status, block checks |
| `GET /accounts/{id}/loans` | loans, EMI schedule, outstanding split (principal/interest/GST) | EMI schedule, loan outstanding |
| `GET /accounts/{id}/charges` | fee + interest entries with **lifecycle state** | fees/financial-charge explanation |
| `GET /accounts/{id}/allocations` | how the last payment was applied, by priority bucket | last payment, allocation complaints |
| `GET /accounts/{id}/delinquency` | DPD, bucket, overdue amount | collections, OTS |
| `GET /accounts/{id}/closure-preconditions` | evaluated blockers: balance, holds, active loans, pending disputes, block codes | account closure |

Non-obvious requirements, from the gaps identified in review §5:
- transactions must distinguish *held* from *posted* (G8);
- limits must itemise holds, not just net them;
- charges must expose the interest lifecycle state, because that is the answer to "why am I being charged interest" (R7);
- closure preconditions must be **evaluated server-side**, not assembled by the client from four calls.

### 3.2 Validation (deterministic, no side effects)

| Endpoint | Purpose |
|---|---|
| `POST /validation/authorise-action` | The ordered pipeline: account active → instrument not permanently blocked → block-code action matrix permits this operation → limit/state sufficient. Returns allow/deny + **reason code** + the guard facts used. |

This one endpoint is Unhold's `validate_service_request` backend. It returns reasons, never prose — the voice agent phrases, the engine decides.

### 3.3 Quote

| Endpoint | Purpose |
|---|---|
| `POST /quotes` | Authoritative EMI / foreclosure / cancellation / fee figure. Returns `quoteId`, amount breakdown (principal, interest, GST, fees), `expiresAt`, and a frozen snapshot of the rate/ programme basis. |
| `GET /quotes/{id}` | Re-validate on execution; fails closed if expired or superseded. |

Without the snapshot, revalidation after a delay (Unhold §7.2.6) is impossible. This is the single most important addition to the CMS API surface (G5).

### 3.4 Mutations (all idempotent, all requiring an approval reference where applicable)

| Endpoint | Purpose | Notes |
|---|---|---|
| `POST /operations/block` | Apply block code (level, type, code, reason) | Rejects permanent-block creation without elevated scope |
| `POST /operations/unblock` | Remove block code | Refuses permanent codes — structural, not policy |
| `POST /operations/fee-waiver` | Post waiver against fee entries | **Requires `approvalRef`**; lands in fee ledger |
| `POST /operations/interest-waiver` | Waive targeted interest entries in a given lifecycle state | Explicit entry IDs, not "waive interest" |
| `POST /operations/loan-conversion` | Execute conversion against `quoteId` + `consentRef` | Posts offset + EMI principal/interest/GST |
| `POST /operations/loan-foreclosure` | Post remaining principal as single entry | Against `quoteId` + `consentRef` |
| `POST /operations/ots-case` | Record OTS case (agreed amount, schedule) | Records, does not compute the amount |
| `POST /settlements/{id}/refund` | Refund a settled transaction | Writes a REFUND settlement, then posts to principal |
| `POST /accounts/{id}/surplus/payout` | Return surplus to the customer | Debits SURPLUS, credits bank clearing |
| `GET /operations/{operationId}` | Read-back: status, voucher IDs, posted entries | **The success oracle** |
| `GET /accounts/{id}/ledgers` | Every sub-ledger with debits, credits, balance | Cash/GL reconciliation |
| `GET /accounts/{id}/ledger` | The common ledger (all codes, all vouchers) | Customer-level statement evidence |

`GET /operations/{operationId}` is what makes Unhold's "never claim success without tool evidence" rule real, and what makes timeout reconciliation a read rather than a guess (G9). Unhold's workflow must require this read-back before a ticket can reach `RESOLVED`.

### 3.5 Events (CMS → Unhold)

Minimum set: `settlement.posted`, `bill.generated`, `payment.received`, `dpd.changed`, `blockcode.applied`, `ots.payment.missed`. These drive outbound jobs and workflow resumption (Unhold §5, §7). One delivery contract, with at-least-once semantics and a dedupe key — because at-least-once is the only thing a bank will give you.

---

## 4. What stays entirely inside Unhold

- Request catalogue, parameter schemas, routing mode, approval hierarchy, financial limits (versioned, effective-dated, audited — G6).
- Consent records bound to `quoteId` (G5).
- Tickets, tasks, statuses, aggregation, SLA.
- Approvals and maker-checker enforcement (G4).
- Outbound jobs, objectives, retry/calling-window policy, `CollectionDisposition`.
- Verification and authentication; the signed customer assertion (G15).
- All conversation, phrasing, clarification, handoff.
- Notification ownership decision (G18) — recommend Unhold owns customer-facing voice follow-up, CMS events feed it, and duplicate suppression lives in Unhold.

---

## 5. Repo layout

```
cms/          separate service, own process + own datastore
  api/ domain/ ledger/ policies/ adapters/ persistence/ tests/
unhold/       separate service, own process + own datastore
  api/ voice/ agents/ tools/ domain/ policies/ workflows/ console/ tests/
contracts/    shared OpenAPI specs + generated types + event schemas
seed/         synthetic customers, programmes, demo scenarios (both engines)
docs/
```

`contracts/` is the only shared code. If a type is needed on both sides, it goes there or it is duplicated deliberately — never imported across the boundary.

---

## 6. What I need from the engine file

When you share it, I'll map these against it before writing architecture:

1. **Runtime and shape** — language/framework, is it a library, a service, or a schema? What is the actual extension point?
2. **State ownership** — does it own persistence, or expect an injected store?
3. **Entity coverage** — which of the 14 components are real code, which are absent? Especially: ledger + double-entry, block-code matrix, limit holds.
4. **Money representation** — decimal, minor units, or float? Rounding rule? This decides whether invariant tests can be exact.
5. **Existing API surface** — anything already callable, and in what style.
6. **Event capability** — does it emit anything, or is it request/response only?
7. **Config model** — is programme config data-driven or hardcoded? Versioned?
8. **Tests** — what invariants does it already assert?

My working assumption — to be corrected by the file — is that it provides the processing engine and entity semantics, and that the API layer, config versioning and event emission are things we add around it rather than get for free.

---

## 7. Sequencing

1. Read the engine file; correct §6 assumptions; confirm entity coverage.
2. Freeze `contracts/` — CMS OpenAPI + event schemas. This is the hard gate; changing it later is expensive.
3. Add the API/config/event layer over the engine; prove the seven invariants from review §6 as tests.
4. Build Unhold's domain + policy engine + workflow against the contract, driven by tests, **no voice yet**.
5. Console, then voice last.
