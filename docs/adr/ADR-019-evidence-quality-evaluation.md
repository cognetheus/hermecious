# ADR-019: Evidence quality is measured on frozen, human-adjudicated samples; the enrollment gate is fail-closed

- **Status:** Accepted on 2026-10-25 by owner delegation (the owner instructed "you decide and go ahead" after reviewing the audit; recorded in EXECUTION_LEDGER.md)
- **Date:** 2026-10-24
- **Source:** `OPUS_P3.4_PROMPT.md`; blueprint §4 P3.4. **Batch 06 (`HERMECIOUS_BATCH_06_P3.4-P4.2.md`) is absent from the repository.**

## Decision

### 1. Definition: displayed factual claim

Everything the product currently shows **as fact** for an account:
- every current `source_supported` fact (the account's Evidence section);
- every P3.2 brief statement whose state is `observed` or `conflicting`;
- every P3.3 assessment dimension shown as `strong` or `moderate` (its reason asserts evidence).

Hypotheses, unknowns and discovery questions are labelled unverified on screen and are not claims. A hypothesis cannot carry an assertion into the Evidence section, because only `source_supported` facts appear there.

### 2. Sample

| Step | Rule |
|---|---|
| Eligible accounts | Non-archived Lahore school accounts |
| Order | `sha256(seed:account_id)` ascending |
| Size | The first 30 distinct accounts (campus key: normalized name and locality) |
| Provenance | `real` (only non-fixture sources); `synthetic` (fixture provider or a "(Synthetic)" name); or `unsourced` (excluded) |
| Corpus status | `SYNTHETIC_CORPUS` if any synthetic account is included (allowed outside production only); `INSUFFICIENT_CORPUS` if fewer than 30 real; otherwise `OK` |

The run stores the seed, the method, the account ids, the excluded accounts with reasons, and a fingerprint over the frozen items and their rights versions.

### 3. Items

Items are rights-safe summaries: claim type and value, or the statement, plus citations (https URL, provider, storage class, rights version, expiry). **No excerpts.**

### 4. Verdicts

- **Allowed verdicts:** `supported`, `unsupported`, `contradicted`, `stale` or `unverifiable`.
- **Who:** owners and operators only, with CSRF and a version check.
- **History:** append-only revisions with reviewer id and reason.
- **When `supported` is refused (409):** if the cited evidence is not currently usable (expired, metadata-only, superseded, or `revoked` because the source's provider rights were withdrawn or narrowed, as in ADR-017's proposed amendment) or is contradicted. Finalization re-checks the same way, so an item judged `supported` whose rights are withdrawn later leaves the numerator.

### 5. Metric

**supported / all items.** Supported items whose evidence lapsed before finalization do not count.

`decide_result` returns:

| Result | When |
|---|---|
| `BLOCKED` | Corpus status is not `OK` |
| `FAILED` | 0/0 |
| `FAILED` | Below 90% (integer arithmetic) |
| `FAILED` | Any failed item still displayed as fact |
| `PASSED` | Otherwise |

Finalization is refused while items are unreviewed (the state reads `INCOMPLETE`). A replay returns the finalized run.

### 6. Remediation

- **Facts:** a failed fact is withdrawn through the **P1.4 correction chain**, demoted to hypothesis with unknown confidence. The reason cites the evaluation, and an append-only link records which correction it was. The resulting P3.2 and P3.3 digest changes flag reassessment.
- **Derived statements:** they follow once the brief and assessment are regenerated.
- **Post-remediation run:** a `post_remediation` run reuses the baseline's accounts. The baseline's verdicts and result are never rewritten.

### 7. Gate

`GET /api/v1/evidence-evals/gate` reports `enrollment_allowed: true` only when the latest finalized run is `PASSED` with corpus `OK`. Otherwise it reports `CLOSED` with the reason. P4.1 must consult it.

Current code (factual description; the expiry was added by audit commit ba7b7da and was missing here): the gate also closes, with status `EXPIRED`, once the latest finalized run is more than 90 days old (`GATE_MAX_AGE`), so the audit must be repeated. `status` is that run's `result` (`PASSED`, `FAILED` or `BLOCKED`), `EXPIRED`, `BLOCKED` when no run is finalized, or `KNOWN_FAILURES_DISPLAYED` (see the amendment below).

## Amendment (proposed, awaiting owner)

Audit group G10 (2026-12-09) tightened the following. Each one only closes or hardens something. None of them opens the gate in a case where it was closed before.

1. **Known failures keep the gate closed (F103).** "The latest finalized run is PASSED" is a necessary condition, not a sufficient one. The gate now also stays closed, with status `KNOWN_FAILURES_DISPLAYED`, while any claim is still displayed as fact and its latest finalized human verdict is a failure. The check covers every finalized run of the organization. A claim is identified by fact id, or by account, key and text for derived statements. A later finalized `supported` verdict on the same claim supersedes an earlier failure. This implements the P3.4 prompt's "zero known unsupported factual assertions left displayed": without it, a passing sample on another seed could hide failures from an earlier sample.
2. **Sample manifest (F105).** The run detail and report now include `sampled_accounts`: every sampled account, in frozen order, with its name, locality, current provenance and number of displayed claims. Accounts with no displayed claim are included.
3. **Override dimensions (F108).** For a P3.3 dimension a reviewer changed, the frozen item states the reviewer's reason ("Reviewer override: …") and cites the reviewer's evidence. It no longer shows the machine reason and facts.
4. **Redaction (F109).** Verdict and remediation reasons are scrubbed of phone numbers and emails when written, matching approvals and contact reviews.
5. **Database immutability (F112, migration 0039).** A finalized run cannot be updated or deleted. A run's frozen sample (seed, accounts, fingerprint, corpus counts) cannot change at all. Frozen items cannot be deleted. Only an item's `verdict` and `version` can change, and only while its run is open.

**Open question for the owner (F102, not implemented):** should the 90% threshold also apply to the baseline that a `post_remediation` run (or a fresh baseline after remediation) follows? Today a 10/30 baseline whose 20 failures are withdrawn can be followed by a 10/10 run that opens the gate. Safe default until the owner decides: no change to the code. The gate stays closed in production today because EVAL-07 has not run.

## Consequences

The production quality claim requires a real 30-account audit by a person (EVAL-07). Fixture and mechanism tests never satisfy it.

## Rollback

- **Stop:** stop creating evaluations. The gate stays closed (fail-closed).
- **Keep:** runs, verdicts and remediation links are retained.
- **Schema:** downgrade 0013 only on a disposable database.
