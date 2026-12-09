# Evidence evaluation contract (P3.4)

Decision record: [ADR-019](../adr/ADR-019-evidence-quality-evaluation.md). Code: `apps/api/app/evaluation/`. UI: `/quality`.

## Endpoints

| Route | Roles | Behaviour |
|---|---|---|
| `POST /api/v1/evidence-evals` | owner, operator (CSRF) | `{kind: baseline\|post_remediation, seed, idempotency_key, baseline_run_id?, allow_synthetic?}`. 201, or 200 on replay. A reused key with a different request gives 409. `allow_synthetic` is refused in production |
| `GET /api/v1/evidence-evals[/{id}]` | any | The run (and its items), with `state`: PASSED, FAILED, BLOCKED, INCOMPLETE or READY_TO_FINALIZE. The single-run read also returns `sampled_accounts` |
| `GET /api/v1/evidence-evals/{id}/report` | any | Redacted export: counts, fingerprint, `sampled_accounts`, items and verdict history. Reviewer ids only; no excerpts or contact details. A frozen dimension claim that quotes a reviewer override reason has its phone numbers and emails redacted |
| `POST /api/v1/evidence-evals/{id}/items/{item_id}/verdict` | owner, operator (CSRF) | `{verdict, reason, expected_version}`. 409 when stale, finalized, or `supported` on evidence that is not usable (expired, metadata-only, superseded or rights `revoked`) or is contradicted. Phone numbers and emails in `reason` are replaced with `[REDACTED_PHONE]` / `[REDACTED_EMAIL]` before storage |
| `POST /api/v1/evidence-evals/{id}/items/{item_id}/remediate` | owner, operator (CSRF) | `{reason}`. Failed fact items only. Demotes the fact through a P1.4 correction and records the link. The reason is redacted like verdict reasons. Replay-safe |
| `POST /api/v1/evidence-evals/{id}/finalize` | owner, operator (CSRF) | `{expected_version}`. 409 while items are unreviewed. Replay-safe |
| `GET /api/v1/evidence-evals/gate` | any | `{enrollment_allowed, status, reason, run_id?}`. Fail-closed. `enrollment_allowed` is true only when the latest finalized run is `PASSED` with corpus `OK`, was finalized no more than 90 days ago, and no claim whose latest finalized verdict is a failure is still displayed as fact. `status`: `BLOCKED` (no finalized run, or a blocked corpus), `FAILED`, `PASSED`, `EXPIRED` (older than 90 days) or `KNOWN_FAILURES_DISPLAYED` |

`sampled_accounts` lists the frozen sample in order: `{account_id, canonical_name, locality, provenance_now (real | synthetic | unsourced), claims}`. Accounts with `claims: 0` display no claim but still count toward the sample.

Runs and items are immutable in the database (migration 0039). A finalized run cannot change at all, and nothing can change a run's frozen sample. While a run is open, only an item's `verdict` and `version` can change. Verdicts and remediations are append-only.

## Reported counts

| Count | Meaning |
|---|---|
| `accounts`, `real_accounts`, `synthetic_accounts` | Sample size and provenance |
| `accounts_without_claims` | Sampled accounts with no displayed factual claims (zero-fact accounts are still counted) |
| `excluded_accounts` | `{id: reason}`, where reason is `duplicate_campus_record`, `no_sources` or `synthetic_not_eligible` |
| `items`, `pending` | Total claims and claims not yet reviewed |
| `numerator` / `denominator` | Supported claims out of all claims |
| `still_displayed_failures` | Failed claims still displayed as fact |
