# School operations brief contract (P3.2)

Decision record: [ADR-017](../adr/ADR-017-school-operations-brief.md). Code: `apps/api/app/signals/`.

## Snapshot view

| Field | Meaning |
|---|---|
| `id`, `rubric_version` (`school-signals-1.0`), `input_digest`, `inputs`, `linked_listings`, `created_at`, `created_by` | Identity and inputs of the snapshot |
| `signals` | Exactly six keys in canonical order (below), each a `Signal` |
| `citations` | `fact_id → {claim_type, verification_status, observed_at, superseded, has_excerpt, source{provider, source_url, storage_class, rights_policy_version, expires_at, expired, attribution}}`. `expires_at` is the source's; `expired` is true once the earlier of the fact's own expiry and the source's has passed. `attribution` is the provider's required credit text (e.g. OpenStreetMap's ODbL notice) or `null`. Never excerpt text |
| `ranking` | Always `null` |

The six signal keys, in order: `campus_footprint`, `operator_autonomy`, `admissions_workflow`, `fee_process`, `public_contact_route`, `operational_complexity`.

Each `Signal` contains:
- `state`: `observed`, `hypothesis`, `conflicting` or `unknown`;
- `statement` and `caveat`;
- `question`: one discovery question;
- `fact_ids`, `conflicting_fact_ids` and `stale_fact_ids` (expired or rights-revoked evidence to check again);
- `freshness`: `current`, `aging` (over 365 days), `stale` or `none`;
- `evidence_at`.

## Rules worth remembering

- **Unknown stays unknown.** It is never "no", "weak" or "false".
- **Quoted text stays quoted.** A workflow-signal value appears inside “…” in the `statement`. Any quotation mark inside the value (“ ” „ ‟ ") is replaced with `'`, so the value cannot close the quote and speak in the brief's own voice. On input, signal text is NFKC-normalized and control and bidi characters are rejected (`claims.py`).
- **What notices do not show:**
  - a reception or online admission notice says nothing about internal tools;
  - fee instructions say nothing about reconciliation or arrears;
  - a public phone, email or form is not consent and not owner access.
- **What a listing does not show:** a single map listing or brand says nothing about campus count or buying autonomy.
- **Conflicts** keep both citations.
- **Expired or metadata-only evidence** never certifies an observation. Nor does evidence whose source rights were withdrawn or narrowed (`revoked`), or evidence from a listing whose campus link is in P2.3 reallocation review (`held`, shown as a hypothesis).

## Endpoints

| Route | Access |
|---|---|
| `POST /api/v1/accounts/{id}/school-signals/generate` | owner, operator (CSRF). Serialised per account. 200 when the evidence matches the account's **newest** snapshot, which is returned; otherwise 201 with a new snapshot, even if an older snapshot had the same digest (A → B → A) |
| `GET /api/v1/accounts/{id}/school-signals` | any role. Returns `{latest, needs_reassessment, current_input_digest, history[≤20]}` |
| `GET /api/v1/school-signal-snapshots/{id}` | any role, organization-scoped (404 across organizations) |
