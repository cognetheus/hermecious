# ADR-017: School operations brief is a pinned, pure rubric over current cited facts, stored as immutable snapshots

- **Status:** Accepted on 2026-10-25 by owner delegation (the owner instructed "you decide and go ahead" after reviewing the audit; recorded in EXECUTION_LEDGER.md)
- **Date:** 2026-10-24
- **Source:** `OPUS_P3.2_PROMPT.md`; blueprint §4 P3.2. Batch 05 is absent from the repository (see the ledger).

## Decision

### 1. Rubric `school-signals-1.0`

The rubric (`app/signals/rubric.py`) is pure and deterministic, with no model calls. It has exactly six keys, in this order:

| Key | Built from |
|---|---|
| `campus_footprint` | `campus_count` |
| `operator_autonomy` | `ownership_type`, `decision_authority` |
| `admissions_workflow` | workflow signal, area `admissions` |
| `fee_process` | workflow signal, area `fees` |
| `public_contact_route` | `public_contact_channel` |
| `operational_complexity` | student records, reporting and communication signals; `school_levels`; `software_in_use` only when a product is observed |

### 2. Inputs

The inputs are the account's **current** P1.4 facts (not superseded) plus the number of active reviewed P2.3 links. Each fact is classified by its eligibility now:

| Eligibility | Meaning |
|---|---|
| `usable` | Source-supported, and the fact and its source are current, permitted and not metadata-only |
| `stale` | The fact's own `expires_at` or its source's rights expiry has passed (whichever is earlier) |
| `revoked` | The source's rights no longer permit using it: provider not allowlisted for its storage class, or its descriptor disabled, not enabled in this environment, on another rights-policy version, or no longer licensing the storage class (proposed amendment below) |
| `held` | The fact cites a listing whose P2.3 campus link is in `reallocation_review` and was recorded after linking (proposed amendment below) |
| `unauditable` | A metadata-only citation |
| `hypothesis` | Not source-supported |
| `disputed` | Marked disputed |
| `rejected` | Ignored |

### 3. States

| State | When |
|---|---|
| `conflicting` | Usable facts disagree on an exclusive value (count, ownership, authority), or a disputed fact exists alongside usable ones. Every reference is kept, with no winner |
| `observed` | One or more usable facts |
| `hypothesis` | Only unverified, unauditable, held or disputed evidence |
| `unknown` | Nothing usable. Stale and revoked facts are listed in `stale_fact_ids` for re-checking |

A reviewed listing count is shown as context and is **never** a campus count.

### 4. Wording

Statements are fixed templates; any operator-entered signal text is quoted as data. Each key carries a caveat; for example:
- published fee instructions do not show reconciliation;
- a public channel is not consent;
- complexity is not need or budget.

Each key also carries one respectful discovery question. Nothing scores, ranks or qualifies (`ranking: null`).

### 5. Snapshots (`school_signal_snapshots`, migration 0011)

- **Immutable:** append-only, enforced by a trigger.
- **Deduplicated against the newest snapshot only.** Migration 0011 created a unique constraint on `(organization, account, rubric_version, input_digest)`; the audit fixes in migration 0019 dropped it. Generation now takes the account row lock (`SELECT … FOR UPDATE`), reads its clock under that lock, and compares today's digest with the account's **newest** snapshot only. The input digest covers each fact's id, type, verification status and eligibility now, plus the link count, so a source's rights expiring or being withdrawn is enough to make reassessment due.
- **Generation:** a concurrent or replayed request with the same evidence as the newest snapshot returns that row (201 when created, 200 when replayed). Evidence that changes and changes back (A → B → A) appends a new snapshot with the same digest as an older one, so the current brief is never an older row resurrected from behind B.
- **Reads:** reads report `needs_reassessment` when today's digest differs from the newest snapshot's.

### 6. API and UI

| Route | Access |
|---|---|
| `POST /api/v1/accounts/{id}/school-signals/generate` | owner, operator (CSRF) |
| `GET /api/v1/accounts/{id}/school-signals` (latest, history and flag) | every role |
| `GET /api/v1/school-signal-snapshots/{id}` | every role |

The account page's **School Research** section shows six cards: state, statement, caveat, citations with sanitized https links, rights expiry and the provider's required attribution (for example OpenStreetMap's ODbL notice), freshness, and the discovery question.

## Amendment (proposed, awaiting owner): withdrawn rights and held campus evidence

The audit of 2026-12 found two inputs the rubric did not see. Both now fail closed in code; the eligibility vocabulary grew without a rubric version change, because every brief built only from the earlier classes is unchanged and a brief that cites an affected fact gets a new digest (so `needs_reassessment` is raised). The owner should confirm or ask for a `school-signals-1.1` bump.

- **`revoked`:** P3.1 refuses research and review when a provider's rights are withdrawn, but accepted facts from that source used to stay `observed`. The same rights check (`research.service.rights_refusal`) now runs whenever evidence is read for a brief, a P3.3 assessment, a P4.2 draft or a P3.4 evaluation. Revoked facts never certify; they are listed with stale ones and the statement says the source's rights no longer permit using the earlier evidence. Facts without a provider descriptor (manual entry, first-party websites) are governed by the provider allowlist only, as decided for manual facts.
- **`held`:** when an undo of `confirm_same_campus` leaves the link in `reallocation_review`, facts recorded from that listing after linking are shown as unverified hypotheses for this account until the reviewer settles them.
- **Negative evidence stays binding:** `revoked` and `held` stop a fact from certifying an affirmative observation; they never lift a P3.3 exclusion. A `hard_disqualifier` that would be usable but for withdrawn rights or a held campus link still forces `exclude`, and an override to any other decision is refused with 409; a `review_deferral` in force likewise still nurtures (`qualification.rubric.binding_hard_disqualifiers`; see the ADR-018 amendment). Stale, unauditable or unverified disqualifiers bind no more than before. The owner should confirm this fail-closed default.
- **Citations** carry `source.attribution` and mark `expired` by the earlier of the fact's and the source's expiry.

## Consequences

- Most schools will be mostly `unknown` until research and review add cited facts. That is the intended honest default.
- **P3.3 must read these states as they are:** `unknown` is not "weak", and an observation is not need or intent.

## Rollback

- **Stop:** stop generating briefs.
- **Keep:** snapshots are history.
- **Rubric changes:** require a new version, under which old snapshots remain readable.
- **Schema:** downgrade 0011 only on a disposable database.
