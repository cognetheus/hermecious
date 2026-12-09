# Qualification contract (P3.3)

Decision record: [ADR-018](../adr/ADR-018-four-axis-qualification.md). Code: `apps/api/app/qualification/`.

## Endpoints

| Route | Roles | Behaviour |
|---|---|---|
| `POST /api/v1/accounts/{id}/assess` | owner, operator (CSRF) | `{offer_id?}`. Refreshes the P3.2 brief. 201 creates a new revision; 200 returns the latest when inputs are unchanged. An offer from another organization gives 404 |
| `GET /api/v1/accounts/{id}/assessments` | any | `{latest, needs_reassessment, history[≤20], signal_snapshots}` |
| `POST /api/v1/accounts/{id}/assessments/{assessment_id}/override` | owner, operator (CSRF) | `{expected_revision, reason (3–1000), decision?, dimensions?, evidence_fact_ids?[≤10]}` gives 201. Responses: 409 for a stale revision, a non-latest assessment, a conflict with a hard disqualifier, or `delivery_fit: strong` unless the assessed offer is still published for the account's vertical, at the assessed revision, with a sales-approved capability; 400 for no change or foreign evidence; 422 for unknown fields or values. Phone numbers and emails in `reason` are replaced with `[REDACTED_PHONE]` / `[REDACTED_EMAIL]` before storage and audit |

## Assessment view

| Field | Meaning |
|---|---|
| `dimensions.{customer_fit, need_evidence, accessibility, delivery_fit}` | `{value, machine_value, reason, fact_ids, questions}` |
| `decision` / `machine_decision` | `contact_now`, `investigate`, `nurture` or `exclude` |
| `decision_text` | For `contact_now`: "Research priority: contact candidate — channel eligibility not checked." |
| `blocking` | Why the account is not `contact_now` |
| `decision_fact_ids` | The cited `hard_disqualifier` or `review_deferral` facts behind a machine `exclude` or `nurture`; empty otherwise |
| `questions` | Open questions |
| `channel_eligibility` | Always `not_evaluated` |
| `probability` | Always `null` |
| `revision`, `origin`, `rubric_version`, `offer_id`, `offer_revision_id`, `capability_version`, `override_reason`, `changed_fields` | Provenance and override details |

## New P1.2 claim types

| Claim type | Value | Effect |
|---|---|---|
| `hard_disqualifier` | `{reason: school_closed \| not_a_school \| outside_service_area \| declined_vendor_contact}` | `exclude` when cited, current and auditable. Withdrawn source rights (`revoked`) or a held campus link (`held`) never lift it: such a disqualifier still excludes and refuses other overrides (409) |
| `review_deferral` | `{reason: asked_to_reconnect_later \| contract_in_place \| budget_cycle \| term_in_progress, until: YYYY-MM-DD}` | `nurture` while in force when cited (not lifted by `revoked` or `held`). Nothing is scheduled |

Both drive decisions **only** when they are source-supported, current and auditable. An unverified entry (hypothesis, disputed, stale or metadata-only; a `review_deferral` only while its `until` date is still in the future) yields `investigate` with a blocker and a question. It never yields `exclude` or `nurture` (rubric `school-qualification-1.1`).

`needs_reassessment` is true when the account's evidence, source rights, offer revision, deferral validity or identity has changed since the latest revision. Identity covers the name, city, locality, vertical and active linked discovery listings.

A deferral is in force while `until` is after today's date in Asia/Karachi. A **new** `review_deferral` whose `until` is today or earlier is refused with 400 `VALIDATION_ERROR`, because it would be stored and never respected. A correction of an existing fact may still record a past date. The web form starts the `until` value at 90 days after today (Asia/Karachi) instead of a fixed date.
