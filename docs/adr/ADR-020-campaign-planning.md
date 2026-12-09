# ADR-020: Campaigns are internal planning bound to a published offer; approval is for drafting review only and is gated by evidence quality

- **Status:** Accepted on 2026-10-25 by owner delegation (the owner instructed "you decide and go ahead" after reviewing the audit; recorded in EXECUTION_LEDGER.md)
- **Date:** 2026-10-24
- **Source:** `OPUS_P4.1_PROMPT.md`; blueprint §4 P4.1. Batch 06 is absent from the repository.

## Decision

### 1. Campaign

Each campaign records:
- an organization, a name, schools in Lahore, and an optional district;
- a **pinned published offer revision** and its capability version;
- typed `campaign-rules-1.0` target rules: an allowlisted structure covering decisions, per-dimension minimums, localities and explicit exclusions; no expressions;
- downward-only local budgets: preview ≤30, approvals ≤10 per day, drafts ≤10 per day;
- a revision number;
- a mode, `live` or `fixture`.

**Status transitions:**

| Transition | Rule |
|---|---|
| `draft → active` | Live campaigns only, with the evidence-quality gate open and the offer still published |
| `active ↔ paused` | Pausing from `draft` or `active`; resuming re-checks the gate |
| any → `cancelled` | Terminal |

`active` means internal planning only.

### 2. Preview

The preview is a pure read and writes nothing. It covers every school account in the organization (up to 500), each evaluated with explicit reasons:

| Area | Reasons |
|---|---|
| Assessment | `unassessed`, `stale_assessment`, `assessed_against_other_offer`, `decision_*`, `below_minimum:<dimension>` (unknown never meets a minimum) |
| Account | `other_city`, `account_archived` |
| Provenance and mode | `synthetic_account` / `unsourced_account` (live mode); `real_account_in_fixture_campaign` (fixture mode) |
| Targeting | `manually_excluded`, `locality_*`, `beyond_preview_limit` |

Ordering is stable. Each item carries an `item_digest`, and the preview as a whole carries a digest; paging with a stale digest gives 409.

### 3. Membership

- **`approve`:** "approved for drafting", **never contact authorization** (`contact_authorized: false`).
  - Requires `expected_revision` and the previewed `item_digest`, plus an idempotency key; a reused key with a different payload gives 409.
  - Re-evaluated under the campaign lock: the campaign must be draft or active, the gate open (live mode) or the environment non-production (fixture mode), the offer still published, and the account still qualifying.
  - Consumes one unit of the atomic Asia/Karachi-day approval budget.
  - **Concurrent approvals converge.** An existing membership is checked first, and no budget is consumed again.
- **`exclude`:** always allowed, overrides an earlier approval, and **always wins** (a later approve gives 409).
- **Staleness:** approved members whose rules, offer, assessment or evidence changed are marked `stale` and `drafting_blocked` (P4.2 must honour this).

### 4. Budgets

`campaign_daily_usage` counters run on Asia/Karachi days, using an atomic `UPDATE … WHERE used < limit`. These are not channel limits.

### 5. Fixture mode

Fixture campaigns exist so P4.x can be built while the real P3.4 gate is closed.
- They are refused in production.
- They take synthetic accounts only and never activate.
- They are labelled test-only everywhere.

## Amendment (proposed, awaiting owner): audit G11 corrections, 2026-12-09

This note records how the code behaves after the audit G11 fixes. It does not change the Status line.

- **District is a label only.** The optional `district` is stored and shown, but targeting ignores it.
  - Only `localities_include` and `localities_exclude` filter candidates.
  - The P1.2 `areas` table is not referenced.
  - Open owner question: should a non-null district filter candidates (for example as an implicit locality, with reason `outside_district`)? Until the owner decides, use localities to target an area.
- **Pause and resume.**
  - The only way out of `paused` is `activate` (to `active`), which is live-only and re-checks the gate and the offer, or `cancel`.
  - A paused **fixture** campaign therefore cannot approve or draft again; its only exit is `cancel`.
  - A paused **live** campaign can be activated again once the gate is open and the offer is still published.
  - Open owner question: should a `resume` transition (paused → draft) exist?
- **The preview cap applies to approval too.** A qualifying account ranked past `budgets.preview_limit` (same order as the preview) is refused with 409 `beyond_preview_limit`. Before this fix, only the UI hid its Approve button.
- **Staleness and `drafting_blocked`.**
  - `stale` also lists `account_archived` when an approved member's account has been archived.
  - `drafting_blocked` is true when any of these holds: the member is not `approved_for_drafting`; it is stale; the campaign is not `draft` or `active` (paused or cancelled); or the gate is closed for a live campaign (or a fixture campaign is in production).
- **Audit trail.** The campaign detail carries `audit`: the newest 50 `campaign.*` audits, newest first, with action, actor, time and details. Free text in the details is scrubbed of phone numbers and email addresses. Approval history stays visible after an exclusion overwrites the membership row.
- **Free-text validation.** Names, districts and reasons have their whitespace collapsed before the length check, so a padded value that would be too short gives 422.
- **Every response carries `notice`.** This now includes `exclude`, which also carries `contact_authorized: false`.
- **Re-approving a stale member.** This is unchanged: `approve` on an existing member converges and does not refresh its snapshot.
  - A stale member stays blocked, and a new campaign is the way forward.
  - Open owner question: should `approve` re-validate a stale member and refresh its snapshot?

## Consequences

**No real (live) candidate can be approved anywhere until EVAL-07 passes.**

## Rollback

- **Stop:** pause or cancel campaigns.
- **Keep:** the history and the append-only command ledger.
- **Schema:** downgrade 0014 only on a disposable database.
