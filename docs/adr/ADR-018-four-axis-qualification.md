# ADR-018: Qualification is four separate ordinal dimensions with fixed precedence; contact_now is a research priority only

- **Status:** Accepted on 2026-10-25 by owner delegation (the owner instructed "you decide and go ahead" after reviewing the audit; recorded in EXECUTION_LEDGER.md)
- **Date:** 2026-10-24
- **Source:** `OPUS_P3.3_PROMPT.md`; blueprint §4 P3.3. Batch 05 is absent from the repository (see the ledger).

## Decision

### 1. Rubric `school-qualification-1.0`

`app/qualification/rubric.py` is pure. Each dimension is `strong`, `moderate`, `weak` or `unknown` and carries a reason, cited fact ids and open questions. `unknown` (no evidence) is never `weak`.

**`customer_fit`**

| Value | When |
|---|---|
| `weak` | A cited source states a chain campus whose decisions sit with a head office (central mandate) |
| `unknown` | Sources disagree on size |
| `strong` | A cited source states ≥2 campuses or ≥2 levels |
| `moderate` | Any observed operations signal |
| `unknown` | Otherwise |

**`need_evidence`** (reasons always say "workload evidence, not a confirmed problem or purchase intent")

| Value | When |
|---|---|
| `strong` | Two or more observed areas, including operational complexity |
| `moderate` | One observed area |
| `weak` | Only hypotheses |
| `unknown` | Otherwise |

**`accessibility`** (a route is never permission to send marketing)

| Value | When |
|---|---|
| `weak` | Decisions sit with a head office |
| `strong` | A form or email route plus a cited owner or principal as decision maker |
| `moderate` | A form or email route only |
| `weak` | Only a generic phone number or social page |
| `unknown` | Otherwise |

**`delivery_fit`** (no invented capabilities)

| Value | When |
|---|---|
| `unknown` | No offer |
| `weak` | The offer is unpublished, for another vertical, or has no sales-approved capability |
| `strong` | A published capability (mapped by code) matches an observed area |
| `moderate` | A published offer with no matching area |

### 2. Precedence

1. `exclude` only on a current, auditable `hard_disqualifier` fact (new P1.2 claim type).
2. `nurture` only on a current, auditable `review_deferral` whose `until` date is still in the future (new P1.2 claim type). No reminder is created.
3. `contact_now` only if fit, need and access are each ≥ moderate, delivery is strong, no P3.2 key is conflicting or has stale facts, and no unverified possible disqualifier exists.
4. Otherwise `investigate`, listing what blocks `contact_now`.

There is no percentage and no composite. `channel_eligibility` is always `not_evaluated` (a database check enforces it). The UI reads: "Research priority: contact candidate — channel eligibility not checked."

### 3. Persistence (migration 0012, `assessments`)

- **Append-only revisions** per account, numbered under an account row lock.
- **Each revision records:**
  - origin (`rubric` or `override`);
  - the four dimensions and the decision;
  - rubric version and input digest;
  - the P3.2 snapshot id;
  - offer id, published revision id and capability version;
  - the machine explanation and questions.

**`POST /accounts/{id}/assess`:**
- It first refreshes the P3.2 brief.
- It adds a revision only when the input digest changes; otherwise it returns the latest revision (machine or reviewer). The digest covers the brief digest, the offer's published revision and capabilities, and deferral validity.
- Reads flag `needs_reassessment`.

### 4. Override

`POST /accounts/{id}/assessments/{assessment_id}/override` (owner or operator, CSRF).

**Requires:**
- the latest assessment id and `expected_revision`, otherwise 409;
- a reason;
- typed changes to the decision or dimensions (extra fields give 422; no change gives 400);
- evidence ids that are current facts of the account.

**Refused (409):**
- any decision other than `exclude` while a cited hard disqualifier exists;
- `delivery_fit: strong` without a published offer revision. Audit commit ba7b7da added this check and it was missing from this ADR. The G10 amendment below tightens it.

**Effect:** a new revision that keeps the machine explanation and machine values, with an `account.assessment_overridden` audit holding before and after values.

## Amendment (proposed, awaiting owner)

Audit group G10 (2026-12-09) made the following changes. Each one only makes `contact_now` and `strong` harder to reach.

1. **Unverified deferrals (F094, rubric `school-qualification-1.1`).** A `review_deferral` that is still in force but not usable (hypothesis, disputed, stale or metadata-only; not rejected) now blocks `contact_now`. It gives `investigate` with the blocker "an unverified possible deferral needs checking" and a question. It never gives `nurture`. This follows QUALIFY-05 ("guessed future interest -> investigate") and the qualification contract ("An unverified entry yields `investigate` with a question"). Under 1.0 it was ignored, and `contact_now` could still be reached. §2 item 3 should therefore read "...and no unverified possible disqualifier or in-force deferral exists".
2. **Identity in the digest (F095).** The input digest also covers the school's identity: canonical and normalized name, city, locality, vertical, and the ids of the active linked discovery listings. A rename, a move or a swapped listing link (even with the same count) now flags `needs_reassessment` (spec step 4).
3. **Strong delivery overrides (F096).** An override to `delivery_fit: strong` now requires the assessed offer to be published *now*, for the account's vertical, with a sales-approved capability, at the revision the assessment recorded. Otherwise it gives 409 ("reassess first").
4. **Decision citations (F099).** The assessment view returns `decision_fact_ids`, the cited disqualifier or deferral behind a machine `exclude` or `nurture`. The UI lists each cited fact for the decision and for every dimension.

## Amendment (proposed, awaiting owner): withdrawn rights never lift an exclusion

The 2026-12 audit (G09) added two P3.2 eligibility states, `revoked` (the source's rights were withdrawn or narrowed) and `held` (the fact cites a listing whose campus link is in P2.3 `reallocation_review`); see the ADR-017 amendment. Read literally, "current, auditable" would let either state turn an `exclude` into `investigate` and let an override reach `contact_now`. Code keeps the fail-closed reading instead: a `hard_disqualifier` that would be usable but for `revoked` or `held` still forces `exclude`, and overrides to any other decision are refused with 409. The machine reason says the disqualifier is kept although its rights were withdrawn or its link is under review. Stale, unauditable, unverified, disputed or rejected disqualifiers bind no more than before. The same reading applies to a `review_deferral` still in force: withdrawn rights or a held link do not lift `nurture`.

## Rubric change log

| Version | Change |
|---|---|
| `school-qualification-1.0` | Initial rubric (2026-10-24). Audit commit ba7b7da later changed deferral validity under the same version: a deferral now ends on the Asia/Karachi calendar day, not the UTC day, and a malformed stored `until` is treated as not in force. That fix stayed at 1.0. Whether to treat it as a bug fix under 1.0 or to record it retroactively as 1.0.1 is an owner call. Rows written before and after it share the label. |
| `school-qualification-1.1` | 2026-12-09, audit group G10 (proposed, awaiting owner): unverified in-force deferrals block `contact_now` (F094), and the digest covers school identity (F095). Every assessment written under 1.0 now reads `needs_reassessment: true` until it is reassessed. This fails closed: campaign eligibility and drafting treat a stale assessment as blocking. |

## Consequences

Accuracy is an **unmeasured hypothesis** until P3.4's evaluation. The synthetic fixtures prove only the rules.

## Rollback

- **Stop:** stop assessing.
- **Keep:** assessments are history.
- **Rubric changes:** require a new version.
- **Schema:** downgrade 0012 only on a disposable database.
