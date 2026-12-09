# Campus identity resolution contract (P2.3)

Decision record: [ADR-014](../adr/ADR-014-campus-identity-resolution.md). Code: `apps/api/app/resolution/`. Gold fixtures: `apps/api/tests/fixtures/identity_gold_v1.json`.

> A suggestion is not a merge. Only a human decision creates an association, every decision is appended to history, and undo never deletes sources, candidates, accounts or facts.

## Outcomes

| Resolution | When | Stored? |
|---|---|---|
| `exact_reobservation` | Same organization, provider and external key | No: P2.2 staging updates the one candidate row (revision and audit with the previous values) |
| `suggest_review` | Similar same-script names with the same locality or precise points ≤150 m apart; or different names at precise points ≤50 m apart | Yes, `pending` |
| `insufficient_evidence` | Similar names but no site evidence, area-centre ambiguity, same provider with different ids, no comparable script, or a missing city | Yes, `pending` |
| `distinct` | Different city, branch, locality or coordinates; dissimilar names; a chain domain without site evidence | No; counted in the run report |

**Website domain: matcher-level only.** `matcher.Side.website_domain` is never filled by the service: neither `discovery_candidates` nor `accounts` has a permitted website or domain field. So `shared_domain_weak` and `chain_without_site_evidence` (and the `domain` feature's non-`unknown` values) occur only in the matcher's gold cases, never on a stored suggestion or in a run report, until a permitted website field is staged. Production stays conservative: same-name chain listings without locality give `insufficient_evidence`.

**Reason codes:**
- `same_provider_same_external_key`
- `different_city`, `missing_city`
- `conflicting_branch`, `different_locality`, `coordinate_conflict`
- `no_comparable_name_script`, `name_dissimilar`, `co_located_different_names`
- `name_exact`, `name_near`
- `same_locality`, `coordinates_near`, `area_center_ambiguous`, `locality_unknown`
- `same_provider_distinct_ids`
- `shared_domain_weak`, `chain_without_site_evidence`

**Feature keys** (labels and scores only, never upstream text):
- `buying_authority` (always `unknown`)
- `same_provider`, `city`
- `name_match`, `name_similarity`, `name_script`
- `branch`, `locality`
- `distance_km`, `location_precision`
- `domain`

## HTTP

| Route | Roles | Notes |
|---|---|---|
| `POST /api/v1/identity/resolve` | owner, operator (CSRF) | Synchronous run. Returns `algorithm_version`, the candidate and account counts, `pairs_considered`, `skipped_common_blocks`, `outcomes`, and the created, recomputed, superseded and unchanged counts plus `evidence_changed_on_reviewed`. Writes a `identity.resolution_run` audit |
| `GET /api/v1/identity/suggestions?status=&limit≤50` | any role | Organization-scoped. Each item carries both sides' summaries, features, reasons, status, version and `buying_authority: unknown` |
| `GET /api/v1/identity/suggestions/{id}` | any role | The above plus the decision history; 404 across organizations |
| `POST /api/v1/identity/suggestions/{id}/decisions` | owner, operator (CSRF) | Body `{command_id, action, expected_version, reason (3–1000)}`; extra fields give 422. Returns the suggestion plus `decision_id`, `replayed`, `held_fact_ids` and `link_id` |

**Response codes for decisions:**
- **409:** a stale `expected_version`, a reused `command_id` with a different payload, a transition that is not allowed, a candidate already linked to another account, an undo still blocked by held facts, or `confirm_same_campus` of a candidate→account pair whose candidate may no longer be associated (`cannot link: <reason>`: candidate or source rights expired, source storage not permitted, or the provider disabled or unreviewed now; the same rule as P2.4 admission, `app/discovery/rights.py`).
- **403:** observers, or a missing CSRF token.
- **404:** the suggestion belongs to another organization.

## State machine

```
pending ──confirm──▶ confirmed ──undo──▶ undone ──(confirm | mark_distinct | defer)──▶ …
   │                    │
   │                    └─undo with held facts──▶ reallocation_review ──undo (facts corrected)──▶ undone
   ├─mark_distinct──▶ distinct ──undo──▶ undone
   └─defer──▶ deferred ──(confirm | mark_distinct | undo)
```

**Resolver re-runs:**
- **Evidence** is the candidate revisions plus the fresh comparison's reason codes and features, so a change on the account side (name, locality, aliases) counts too.
- An open suggestion (`pending`, `deferred` or `undone`) whose evidence changed is recomputed (version +1, `evidence_changed_at` cleared). A pending or deferred one becomes `superseded` if the pair is now distinct; an `undone` one stays `undone` (a reversed human decision waits for a human) with the new reasons.
- A reviewed suggestion (`confirmed`, `distinct`, `reallocation_review`) keeps its status, version and explanation and gains `evidence_changed_at`. This includes confirmed candidate→account pairs that are linked; a linked pair never gets a *new* suggestion.
- A decision taken from an open status clears `evidence_changed_at`, so a later change is flagged again; an undo keeps it.
- `created` counts only rows this run inserted; a pair inserted first by a concurrent run counts as `unchanged`.

**Undo and links.** A suggestion's active link is either the P2.3 link made by confirming a candidate→account pair, or a P2.4 *twin link*: when a confirmed candidate↔candidate pair's other listing is already admitted, `accept_new` joins this listing to that account with a link carrying the suggestion id (ADR-015). Undo checks held facts against the source of **the linked listing** (`link.candidate_id`, which may be the right candidate), never against the other listing. Undo ends only the link; the listing's P2.4 review row keeps its historical `accepted` decision and the candidate keeps `admitted`, and any later admission of it goes through review again (an undone `suggest_review` suggestion blocks `accept_new` until it is decided).

## Tables (migration 0008; decision evidence 0031)

**`identity_suggestions`**
- Unique on `(org, left, right, algorithm_version)` or `(org, left, account, algorithm_version)`.
- `left_candidate_id < right_candidate_id` (canonical order).
- Exactly one counterpart: another candidate or an account.

**`identity_decisions`**
- Append-only (a trigger raises on UPDATE or DELETE).
- Unique on `(org, command_id)`.
- Since migration 0031: `evidence_source_record_ids` and `evidence_json` (suggestion version, algorithm, resolution, reason codes, features, left/right revisions and `evidence_changed_at` as the reviewer saw them). NULL on decisions recorded earlier. `GET /suggestions/{id}` returns them per decision as `evidence_source_record_ids` and `evidence`; the `identity.decision` audit carries the source ids.

**`candidate_account_links`**
- One active link per candidate (partial unique index).
- Ending a link sets `unlinked_at` and `unlinked_by` together.

**Foreign keys:** all are composite with `organization_id`, so cross-organization links are impossible at the database level.

## Limits stated honestly

- **Gold-set scope:** results are measured on 26 fictional, labelled pairs (`campus-identity-gold-v1`): 3 exact, 6 suggest, 11 distinct, 6 insufficient, and **0 automatic merges of different identities**. That is not a general accuracy figure.
- **Blocking limit:** blocks of more than 60 candidates sharing one token are skipped (`skipped_common_blocks`). Pairs that share only very common tokens are not proposed.
- **Transliteration:** Urdu and English are never matched to each other through transliteration.
