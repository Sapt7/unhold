# Unhold × Vegapay CMS — Document Review and Integration Analysis

**Reviewed**
1. `UNHOLD_SYSTEM_SPEC.md` — 303 lines, requirements proposal for an agentic voice operations platform. Explicitly states its requirements are proposed, not implemented.
2. `Vegapay - Credit Management System - Product Specification Document v1.00` — 22 pages, status *Draft*, owner Kshitij Saxena, 14 components + customer lifecycle + ledger/transaction flow.

**Status caveat.** Both are pre-build design documents. Nothing in either describes running software, and no number in either is measured. Everything below is analysis of *intent*, and the two documents must not be cited as evidence of capability.

---

## 0. Bottom line

The two documents describe **adjacent halves of one product** and are more complementary than overlapping.

- Unhold specifies the conversation and orchestration layer, and deliberately leaves "banking systems" as an unmodelled box (§3, §9).
- The Vegapay CMS fills that box: account, card, limit, ledger, billing, fees, interest, loans, disputes, delinquency, OTS, GL.
- **The most important structural finding:** the CMS has no customer-facing workflow layer at all. Nine distinct capabilities are described as being performed "through the CRM" — fee waivers, block-code changes, dispute creation, provisional credits, chargeback stage updates, OTS cases, write-off decisions, manual adjustments, limit overrides. **Unhold is that missing CRM layer**, with a voice agent in front and a maker-checker console behind.
- Consequence for the build: do not invent a generic "banking API". Make the mock core a **ledger-first, Vegapay-shaped CMS**. Unhold's central correctness rule — *"do not report execution success until confirmed by the authoritative backend"* — is only demonstrable if the backend genuinely owns state, can be read back, and can be reconciled.

---

## 1. What each document is authoritative for

| | Unhold spec | Vegapay CMS spec |
|---|---|---|
| Domain | Telephony, conversation, orchestration, approvals, operations console | Credit-card / credit-line-on-UPI financial core |
| System of record | Service requests, calls, consents, approvals, outbound jobs | Money: ledger, balances, limits, bills, interest, GL |
| Explicit non-scope | Banking state, PAN/PIN handling | Customer comms, promise-to-pay, collections ops, CRM workflow, approval hierarchy |
| Maturity | Requirements proposal; P0/P1 prioritisation open | Draft v1.00; no API contracts, no amounts, no error codes |
| Usable for | Behavioural requirements, acceptance scenarios, guardrails | Entity semantics, status enums, financial invariants, config surface |

Neither document defines the **integration contract** between them. That is the main design work outstanding, and §5 below is a list of the specific holes.

---

## 2. Where Unhold sits: the "through the CRM" inventory

Every one of these CMS statements implies an external actor that the CMS spec never defines. That actor is Unhold.

| CMS behaviour (source) | Unhold equivalent |
|---|---|
| "Bank operations staff can also manually waive any fee through the CRM as an override" (p15) | NSTP *fees and charges waiver* + Approval inbox |
| "Block codes can be applied manually by bank operations staff through the CRM" (p13) | *Account/card block & unblock* requests (STP / conditional) |
| "A dispute is raised through the CRM interface by the bank's customer service team" (p14) | *Chargeback / transaction dispute* complaint |
| "The bank may choose to provide a provisional credit … available through the CRM" (p14) | Fraud hybrid flow: immediate protective action (NSTP, discretionary) |
| "Stage updates and resolution amounts are entered via the CRM" (p14) | `PENDING_INVESTIGATION` task, evidence capture |
| "An OTS case is created with an agreed settlement amount and payment schedule" (p17) | Outbound *OTS* use case + approval routing |
| "The write-off decision is taken manually by authorised bank personnel through the CRM" (p17) | Approver role, maker-checker separation |
| "Dispute initiation, provisional credits, fee waivers, OTS case creation, and block code overrides are all performed through CRM actions that flow into the CMS" (p5) | The request catalogue, in one sentence |
| "The CMS does not send messages directly. Instead, it sends scheduled events to a marketing automation platform" (p13) | `send_customer_notification` adapter |

**So Unhold §11 (Operations console) is not an add-on.** It is the CRM screen set the CMS assumes exists, narrowed to voice-originated work. This is also the strongest argument for demoing the two together rather than separately: a voice agent that can invoke these paths, plus an approval console, is visibly *the missing half* of the CMS diagram.

---

## 3. Capability mapping: Unhold catalogue → CMS components

Legend — **F** = CMS fully supplies the authoritative fact/action; **P** = partial, needs extension; **A** = absent from CMS.

### 3.1 Queries (§4.1)

| Unhold query | CMS source | | What Unhold must add |
|---|---|---|---|
| Outstanding balance (billed / unbilled / total) | Transaction ledger | F | Split presentation; the CMS is already explicit that billed vs unbilled are distinct |
| Total / minimum amount due, due date | Bill Management (TAD/MAD, interest-free days, grace period) | F | Nothing — but must read the *current* statement, not compute |
| Available / total credit limit | Limit Management (limit − outstanding − holds) | F | Explain holds (authorisation vs posted) as a distinct case |
| Transaction details | Transaction ledger | P | Authorised-hold vs posted visibility; settlement lag is up to days (p22) |
| Statement | Bill Management | F | Four bill types ⇒ statement structure varies by programme |
| Last payment | Repayment Management (allocation) | F | Allocation breakdown, not just amount |
| EMI schedule | Loan Management (loan + EMI ledger) | F | — |
| Loan outstanding | Loan Management | F | Principal vs interest vs GST split |
| Fees / financial-charge explanation | Fees ledger; Financial Charge lifecycle states | F | This is the *highest-value* query class — see R7 |
| Card / account status | Card Mgmt, Account Mgmt, Block Codes | P | "Status" must be derived from *effective* block code (priority), plus blocked reason class (fraud / delinquency / ops) |
| Product features | Programme config only | P | Nothing customer-facing exists; must be authored content |
| Reward points | — | A | Only "reward redemption fee" exists (p15). No rewards component. **No source of truth** |
| Existing ticket status | — (CRM-owned) | A | Unhold-native; correct that it lives outside the CMS |

### 3.2 Requests (§4.2)

| Unhold request | CMS source / action | | Gap to close |
|---|---|---|---|
| EMI interest waiver | Financial Charge states; Loan Mgmt | P | Which interest entries, which state? Needs an interest-entry targeting model, not "waive interest" |
| Fees and charges waiver | Fees ledger; auto-waiver rules; manual override | P | No amount cap, no prior-waiver history, no approval reference on the waiver |
| Account closure | Account status; ledger; Limit holds; Loans; Disputes | P | Prerequisites are *derivable* but not enumerated; needs an explicit closure-precondition endpoint |
| Card blocking | Card status (temporary/permanent), block code matrix | F | Must split STP protective block from irreversible permanent block |
| Card unblocking | Card status; block code type | F | Permanent block is unremovable by design (p7, p12) — resolves Unhold's fraud-unblock scenario with no LLM judgement |
| Loan conversion | Loan Mgmt (single / multiple / statement / over-limit) | F | Needs a quote token + rate snapshot for consent binding |
| Loan foreclosure | "posts the entire remaining principal as a single entry" (p11) | F | Quote must be authoritative and expiring |
| Loan cancellation | Loan cancellation fee; loan state | P | Cancellation window is not modelled in CMS |
| Account blocking / unblocking | Block codes (level, priority, stacking) | P | **Does not map to a status field** — see G2. Must be modelled as apply/remove block code |
| Card replacement | Card Mgmt + service fee | F | Delivery details have no CMS home |

### 3.3 Complaints (§4.3)

| Unhold complaint | CMS source | | Gap |
|---|---|---|---|
| Bureau reporting | Bureau report generation only | A | No disputed-reporting / rectification entity. No backend action exists |
| Chargeback / transaction dispute | Dispute & Chargeback Mgmt | F | Reason-code catalogue is per programme and per scheme (Visa/MC/RuPay) — must be exposed for validation |
| Fraud / unauthorised transaction | Block codes + Dispute + provisional credit | P | Hybrid split needs defining: protective block (STP), provisional credit (NSTP), investigation (NSTP) |
| Incorrect fees / interest / allocation / billing | Four different components | P | Definitions must carry a `disputedComponent` field, because the investigation queue differs per component |

### 3.4 Outbound (§5)

| Unhold use case | CMS source | | Gap |
|---|---|---|---|
| Surplus transfer | — | A | **Largest gap.** No credit-balance/refund component; NEFT/IMPS is inbound only (p10) |
| Collections | Delinquency Mgmt (DPD, overdue), bill, block codes | P | Promise-to-pay is explicitly *outside* the CMS (p13) — correctly Unhold's `CollectionDisposition` |
| OTS | Write-Off & Settlement (OTS lifecycle) | P | No eligibility policy; no settlement-amount computation basis |
| Chargeback information | Dispute Mgmt (missing-input state) | P | "Missing inputs" is not modelled; Unhold must own the input checklist |
| Pending account closure | Ledger debit balance + closure prerequisites | P | Same derivation gap as account closure |

---

## 4. Where the two specs reinforce each other

**R1 — The CMS validation pipeline is the shape Unhold's policy engine needs.** Account active → instrument not permanently blocked → block-code action matrix → sufficient limit. That is a deterministic, ordered, fail-closed pipeline. Unhold's §7.2.3 ("determine route via policy engine, not Gemini") should be *this* pipeline, extended with eligibility and approval routing — not a parallel rule set in the voice layer.

**R2 — Configuration over code, in both documents.** CMS: programme-level config for fees, bill type, interest rates, block-code matrix, appropriation priorities, loan fees. Unhold: versioned `ServiceRequestDefinition` + `PolicyDefinition`. Same philosophy. Key them by `(institution, programme, product)` so Unhold inherits CMS config instead of duplicating thresholds in prompt text.

**R3 — Voucher IDs are the execution evidence.** CMS GL entries carry voucher ID, debit/credit, CMS GL code mapped to client CBS code (p18). Use the voucher ID as the evidence pointer on the ticket, and the transaction ledger as the reconciliation source for `EXECUTION_UNKNOWN`. This satisfies Unhold §7.2.7 without inventing a new audit trail.

**R4 — Permanent vs temporary blocks solve Unhold's hardest acceptance scenario for free.** "Permanently blocked card cannot be unblocked" (p7) and permanent block codes "cannot be removed once applied" (p12). The fraud-unblock scenario ("denied/escalated; no unauthorized unblock") becomes a data check, not a model judgement. Stacking/replacement + priority + alias also satisfy "remove only authorized code; evaluate remaining effective restrictions".

**R5 — Data isolation enforces the voice guardrails structurally.** The CMS stores no PAN, CVV, expiry or PIN — only references to the switch (p8); VPA likewise lives at the switch. This makes Unhold §12's "never ask for PIN/CVV/OTP in model-visible audio" enforceable by architecture: the voice agent has no field to ask for.

**R6 — Secure input collection has a precedent to reuse.** The CMS already hosts bank-controlled web pages for co-brand partners precisely because sensitive data must not sit with a third party (p6). Unhold's `initiate_secure_input_collection` (beneficiary details, chargeback documents) should extend that same pattern rather than introduce a second secure-channel stack.

**R7 — The interest lifecycle is the demo's best query.** Deferred / accrued-unbilled / accrued-billed / waived / liquidated (p15–16) explains *why* a fully-paying customer sees no interest and a partial payer does, and it gives the waiver use case a precise target (which entries, which state) instead of an ambiguous "waive interest".

**R8 — Collections boundary is already clean.** CMS owns DPD, block-code escalation, bureau reporting and OTS lifecycle; it explicitly excludes promise-to-pay, agency assignment and field collection (p13). That matches Unhold §5 exactly, so the seam needs no negotiation — only an event contract.

---

## 5. Conflicts, ambiguities, and gaps

**G1 — Component count is inconsistent.** The text says "thirteen specialised components" (p3); fourteen are described; the table of contents omits Loan Management entirely. Fix before circulating: 14 components, TOC corrected. (Low severity, but it is the kind of error a bank architect will catch in the first read.)

**G2 — "Account blocking" is not a CMS concept.** Account statuses are only `active / suspended / closed` (p7). Restriction is expressed through block codes, which carry level, type, application behaviour, priority and alias (p12). Unhold's *account block / unblock* requests must therefore be specified as **apply/remove block code**, with the code, level and type as required parameters. If this is not fixed now, implementation will invent an `accountBlocked` boolean that the financial core does not have — and the unblock path will silently diverge from the CMS.

**G3 — Blocking is bidirectional but only one direction is safe.** Unhold wants card blocking "STP when authorized … urgent protective path". But a permanent block is irreversible. The design must separate *temporary protective block (STP-eligible)* from *permanent block (NSTP, higher privilege)*. Otherwise an urgent fraud block can accidentally create an irreversible state that no approval can undo.

**G4 — Fee waiver is where the CMS has the least authority.** The CMS supports rule-based auto-waiver and a manual override that works "regardless of whether the waiver rules have been met" (p15). It has no approval hierarchy, no financial cap, no prior-waiver history, and the fee ledger has no approver field. Unhold's `financialLimits`, `approvalWorkflowRef` and `requiresCustomerConfirmation` must therefore live in Unhold, and the CMS waiver endpoint must accept an approval reference that lands in the fee ledger. Without that, "approver approved" and "money moved" are not linked in the audit trail.

**G5 — There is no quote or consent entity in the CMS.** Unhold §7.2.4 requires consent bound to quote, operation **and expiry**, with revalidation after delay (§7.2.6). The CMS produces EMI and foreclosure figures but returns no quote token, no rate snapshot and no expiry. Revalidation after a delay is then impossible to do correctly. Required: a `quote` endpoint returning `quoteId`, `expiresAt`, and a frozen snapshot of rate/programme/amount basis.

**G6 — No policy versioning or effective dating in the CMS.** Configuration is programme-level but unversioned and unaudited. Unhold requires versioned policies with effective intervals and audited config changes (§6), and P0 item 8 is "policy change affecting routing without changing conversational code". As written, that demo would show a config edit with no version history and no audit — which undercuts the point being demonstrated.

**G7 — No ticket entity in the CMS, by design.** Correct, but it means the *split of record* must be stated explicitly: **Unhold is system of record for work; the CMS is system of record for money.** Operational rule: a ticket is not `RESOLVED` because a tool returned 200 — it is resolved when the CMS read-back shows the effect. Recommend an explicit evidence-check step in the workflow, not an implicit assumption in the tool wrapper.

**G8 — Batch timing is unaddressed on the Unhold side.** The CMS posts settlement hours or days after authorisation, matches against holds, and flags mismatches (p22). Two consequences Unhold has not accounted for: (a) "transaction details" queries must distinguish authorised-hold from posted, or the agent will confidently tell a customer a purchase does not exist; (b) outbound triggers fire on *batch* events, so the outbound job service needs a settlement-processed event type, not just a generic "system event".

**G9 — Reconciliation shape is undefined.** The CMS matches settlement records to holds and flags exceptions; Unhold requires "reconcile rather than blindly retry" on timeout. These meet only if the CMS exposes a read-back keyed by the operation ID, e.g. `get_posted_entries(operationRef)`. Then reconciliation is a read, not a guess.

**G10 — Money representation and rounding are unspecified in the CMS.** Unhold requires integer minor units or decimal, currency explicit, no binary floats. The CMS describes GST on fees and on EMI interest, slab/percentage fees, and appropriation priorities — all of which round. Fix paise, rounding mode and GST rate in the demo seed, or quotes will disagree with the ledger by a paisa and the "no duplicate mutation" scenarios will look broken.

**G11 — OTS eligibility has no home.** The CMS owns the OTS *lifecycle* but not eligibility, and offers no basis for computing a settlement amount. Keep eligibility in Unhold's deterministic policy engine, consuming CMS facts (DPD, outstanding, principal/interest/charge split, prior settlements), and let the CMS only *record* the case. The negotiated amount is an authorised NSTP decision and must never be model-computed.

**G12 — Bureau dispute has no backend action.** The CMS generates bureau reports as an output artifact but has no disputed-reporting or rectification entity. Unhold's bureau complaint therefore cannot be "executed" against the demo core. Route it as NSTP investigation with evidence held in Unhold, add a stub "reporting correction request", and label it simulated.

**G13 — Surplus transfer has no supporting component.** There is no credit-balance or refund component, and NEFT/IMPS is inbound only (p10). Note also that beneficiary validation cannot use CMS data — the CMS deliberately holds no beneficiary or card data. Either scope surplus transfer out of the demo, or add a clearly-labelled simulated payout/beneficiary adapter outside the CMS.

**G14 — Two catalogue items have no source of truth.** Reward points (only a redemption *fee* exists) and product features (only programme config). Either author them as content/config in Unhold, or drop them from the demo catalogue. Do not let them appear in the voice demo and be improvised.

**G15 — Authentication has no CMS counterpart.** The CMS assumes the transaction switch already authenticated the customer. Unhold must therefore own verification and pass a scoped, server-side identity assertion into CMS calls. The CMS API should be specified as "service credential + signed end-customer assertion", never a `customerId` parameter that could be model-supplied. Unhold §8.1 already requires this; the CMS side needs the matching sentence.

**G16 — Portfolio stage is missing as an eligibility guard.** At 90 DPD an account becomes NPA and balances move to NPA GL accounts; a write-off moves them to loss accounts and applies a permanent block (p17). A fee waiver or interest waiver on a written-off account is financially meaningless yet would pass a naive eligibility policy. Add `portfolioStage ∈ {standard, npa, loss, written_off}` as a mandatory guard in every waiver/loan policy.

**G17 — Terminology will diverge.** Unhold uses *service request*, *ticket*, *task*, *institution*, *STP/NSTP*. The CMS uses *programme*, *client/bank*, *case*, and has no STP/NSTP or task concept. Without a glossary, the backend models, the console labels and the spec will describe the same things with four different words.

**G18 — Communication ownership is split but unstated.** The CMS emits events to a marketing automation platform and does not send messages (p13). Unhold has `send_customer_notification`. Decide which one is customer-facing for voice outcomes, or the same customer will get a CMS-triggered reminder and an Unhold promise in the same hour — which is exactly the kind of duplicate-contact failure Unhold's metrics are meant to prevent.

---

## 6. Consequences for the mock core

If the mock is going to carry Unhold's correctness claims, it needs *financial invariants*, not CRUD. Minimum viable subset, ordered by how much demo value each component unlocks:

| Component | Build? | Why |
|---|---|---|
| Account, Card, Block codes | Yes | Unlocks block/unblock, fraud denial, effective-restriction logic |
| Limit + authorisation holds | Yes | Makes "available limit" real and explains holds |
| Transaction ledger (double-entry) | Yes — **build first** | Single source of truth for balance, billed vs unbilled, reconciliation |
| Bill Management (TAD/MAD, due date) | Yes | Amount-due query, closure prerequisites, collections |
| Fees (flat / % / slab + GST + waiver) | Yes | The NSTP approval thread |
| Loans (single-transaction EMI, foreclosure quote) | Yes | Quote + consent + mutation thread |
| GL vouchers | Yes | Execution evidence, voucher ID audit trail |
| Delinquency (DPD, read-only) | Yes (read) | Collections trigger |
| OTS case | Case record only | "Created once, pending approval" |
| Disputes / chargeback | Stub | Complaint demo only |
| Repayment (full allocation) | Simplified | Last payment + allocation complaint |
| Batch settlement, bureau, rewards, multi-programme | No | Out of demo scope; say so explicitly |

**Invariants that must be tested, because the acceptance scenarios depend on them:**

1. `sum(debits) == sum(credits)` per voucher.
2. `available == limit − outstanding − holds`; never negative after approval.
3. A permanent block is never removable by any path, including approval.
4. Ledger is append-only; corrections are contra entries, never updates.
5. Every mutation carries an `operationId`; replay returns the first result, not a second mutation.
6. Authorisation ≠ posting: the demo must be able to show a hold that has no ledger entry yet.
7. A ticket cannot reach `RESOLVED` without a read-back showing the effect.

---

## 7. Recommended P0 vertical slice

Five threads, each ending in a ledger fact that can be read back on screen. Chosen because together they prove determinism, approval, consent, idempotency and outbound resumption — and because each maps to a named acceptance scenario in Unhold §14.

**T1 — Due amount, then fee waiver (two linked tickets).** Bill Management supplies TAD/MAD/due date → query ticket resolved. Separate waiver request: eligible amount under threshold → STP; above threshold → NSTP. Proves: one call, multiple independent service requests; query closes only on delivered answer.

**T2 — Card block STP, then fraud unblock denial.** Temporary card-level block applied via block-code matrix → read-back shows effective restriction. Then an unblock request against a *permanent* fraud code → policy denies, escalates to human. Proves: STP protective action; irreversible-state protection; no model discretion.

**T3 — Loan conversion with quote and consent.** Eligible transaction → quote (with expiry and rate snapshot) → explicit consent recorded against the quote → ledger shows purchase offset, EMI principal + interest + GST posted → verify. Proves: authoritative amounts, consent binding, single mutation, read-back confirmation.

**T4 — Approver rejects the waiver.** NSTP task → operations console → independent approver rejects with reason → assert **no fee-ledger entry exists**. Proves: maker-checker separation and the negative case, which is the one most demos skip.

**T5 — Outbound collections with conditional OTS.** DPD fact → outbound job → eligibility evaluated within policy → OTS case created **once** (repeat the tool call, assert one case) → pending authorised approval. Plus the non-eligible branch: no offer. Proves: outbound objective revalidation, idempotency, policy-gated settlement.

**T6 (non-thread) — Timeout and replay.** Force a tool timeout after a successful mutation → reconcile via `get_posted_entries` → assert exactly one posting. This is the scenario that separates a credible demo from a scripted one.

---

## 8. Build sequence

Order is driven by one rule from Unhold §16: *implement the domain, mock core, policy evaluator and durable workflow before wiring write-capable AI tools.*

1. Domain schemas + money type (minor units) + versioned programme config.
2. Ledger, block-code matrix, limit holds — with invariant tests before any API surface.
3. Policy engine: eligibility, routing, portfolio-stage and block-code guards; versioned, effective-dated, audited.
4. Tool gateway: typed schemas, scoped identity assertion, idempotency keys, structured error codes. **No LLM yet** — drive it from tests and a CLI.
5. Workflow engine: statuses, task-level processing modes, aggregating parent status, approvals enforced at the data layer.
6. Operations console: service requests, approval inbox, live call, configuration with version history.
7. Voice layer (Gemini Live) and tool wiring — last, because it is the most fragile part of any live demo.
8. Seed scenarios + demo-data-only reset.

Suggested repo layout, merged from both documents:

```
backend/  api/ agents/ tools/ domain/ policies/ workflows/ adapters/ cms/ persistence/ tests/
frontend/ console/ (operations, approvals, config, live call)
infra/  seed/  docs/
```

---

## 9. Open questions

1. **Is the Vegapay CMS the intended mock backend, or only domain inspiration?** This sets fidelity: a faithful subset (ledger, holds, block codes) versus a thin CRUD stub. The recommendation above assumes the former.
2. **Do we have working Gemini Live / Enterprise access at demo time?** Unhold §17 flags this as unverified. If access is uncertain, the browser voice simulator must be a first-class path, not a fallback.
3. **Telephony: browser only, or a provisioned Twilio number?**
4. **Surplus transfer: in or out?** It needs a component neither document has (G13). Cutting it costs one P0 item and buys back credibility.
5. **One product line for the demo** — credit card, or credit line on UPI? Both share the engine (p3), but the instrument, authentication and disclosure language differ, and mixing them mid-demo is a good way to lose an audience.

---

### Appendix — Reference artifacts in this repo

- `docs/reference/vegapay-cms-spec.extracted.txt` — full page-marked text of the PDF (extracted, so it is greppable and diffable).
- `docs/reference/pdf_extract.py` — the extractor used, for regenerating against a revised PDF.
