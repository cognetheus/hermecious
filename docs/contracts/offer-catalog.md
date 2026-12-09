# Offer catalog contract (P1.3)

Hermecious must know what the products can actually do, what is only planned, and which statements the owner has authorized for sales. A sales draft must never turn a brainstorm into a promise.

Code: `apps/api/app/offers/`. Migrations `0004` and `0030`. UI: `/offers`, `/offers/{id}`.

## Model

| Table | Purpose |
|---|---|
| `offers` | One sellable offer per `(organization_id, code)`, under a vertical (`schools`). `status` is draft, published or archived. `version` is the optimistic-concurrency counter. It holds pointers to `current_draft_revision_id` and `published_revision_id`. Both are composite FKs over `(organization_id, id, *_revision_id)` → `offer_revisions(organization_id, offer_id, id)` (migration `0030`), so a pointer can only name a revision of the same offer in the same organization |
| `offer_revisions` | **Append-only** content snapshots, numbered `revision` 1, 2, … per offer. `state` is draft, published or retired. `content_sha256` is the SHA-256 of the canonical JSON content. Creator and approver are organization-scoped user FKs, and approval timestamps are recorded. A partial unique index (`uq_offer_revisions_one_published`, migration `0030`) allows at most one `published` revision per offer, whatever writes the row |

**Immutability is enforced by the database.** Trigger `offer_revisions_immutable` refuses:
- `DELETE`;
- any change to content columns or the digest;
- approval fields changing outside publication;
- any state transition other than `draft → published`, `draft → retired` (superseded or archived) or `published → retired`.

Edits always create a new revision. A CHECK requires published and retired-after-publish rows to carry `approved_by`, `approved_at` and `published_at`.

**`approved_claims_json` (API field `approved_claims`).** Batch 02 §P1.3.1 describes this column as "sales-ready claims only", with owner sign-off. A revision is written as a draft, before any sign-off, so the column cannot hold signed-off claims at insert time, and the column is immutable afterwards. What it holds:
- On every row, only the `approved_for_sales` proposals that individually pass the clock-independent sellability checks of rule 3 below (readiness, evidence reference, approval note, limitations, no commitment). A proposal that fails them is kept in `capability_matrix_json` only.
- It carries owner sign-off only on a published row, or a retired row with `published_at` set (`approved_by`, `approved_at`). On a draft row, or a row retired without ever being published, it is a set of **proposals**, not approved claims.
- Generators never read it. They read the sales-ready projection, which recomputes the claims from the published snapshot.

> **Deviation (proposed, awaiting owner review).** The spec wording "sales-ready claims only" is met only for published and retired-after-publish rows. Renaming the API field to `proposed_for_sale` for draft rows is the alternative; it was not done because it would change the HTTP contract. Revisions written before this rule may hold proposals that fail the checks; publication always re-validates them, so none can become sellable.

## Revision content (`RevisionContent`, strict, `extra="forbid"`)

```json
{
  "capability_version": "build-2026-10-20",
  "capability_matrix": [
    {
      "capability_code": "fee_tracking",
      "summary": "Tracks school fee payments",
      "readiness": "available",
      "approved_for_sales": true,
      "evidence_refs": ["internal-demo:fees-2026-10"],
      "limitations": ["Manual import only"],
      "approval_note": "Demoed against reviewed build"
    }
  ],
  "price_rules": [],
  "exclusions": ["Payroll is not included"],
  "dependencies": ["School provides a fee schedule spreadsheet"],
  "evidence_references": [
    {"ref": "internal-demo:fees-2026-10", "type": "internal-demo", "recorded_at": "2026-10-20T10:00:00Z",
     "description": "Fee tracking demoed against a reviewed build"}
  ]
}
```

- **`readiness`** ∈ `available`, `limited`, `planned`, `unverified`, `not_supported`. The internal matrix may hold any of them.
- **`capability_code`** must match `^[a-z][a-z0-9_]{2,63}$` and be unique within a revision. Ambiguous names such as "Fee Tracking" are rejected.
- **Evidence** is a stable internal reference `type:identifier` with `type` ∈ `internal-demo`, `repo`, `release-note`, `owner-review`, plus a timestamp and description. A plain URL is not accepted as proof. Every reference a claim or price uses must be listed in `evidence_references`. Proof material must not contain student or customer personal data.
- **Text fields** are plain text: no markup (`<`, `>`), no control or bidi characters, and bounded lengths. The UI renders them escaped.
- **`price_rules`**: `code`, `description`, `currency` (`PKR` only), `amount` (> 0, at most 2 decimals), `unit` ∈ `per_student_month`, `per_campus_month`, `per_year`, `one_time`, `approved`, `evidence_ref`.

## Publication rules (owner only, `assert_publishable`)

A revision publishes only if **all** of these hold. Otherwise the request gets 400 and nothing changes:

1. It is the offer's current draft and its stored content still matches `content_sha256`.
2. At least one claim is `approved_for_sales`.
3. Every approved claim:
   - has readiness `available`, or `limited` with at least one limitation;
   - has at least one evidence reference and an `approval_note`;
   - contains **no invented commitments** in its summary, approval note or limitations: delivery timing ("within 2 weeks", "go-live", "delivered in"), SLAs or uptime, guarantees, or "integrates with …".
4. Every price rule is `approved` with an `evidence_ref`, and contains no commitment text.
5. No evidence reference is dated after the publication instant (`recorded_at` later than the server clock).
6. Every other string the sales-ready projection exposes is commitment-free too:
   - every **dependency** (refused outright if it matches the commitment pattern);
   - every **exclusion**, unless it explicitly denies the commitment. An exclusion says what is *not* included, so "No uptime SLA is offered" or "Go-live dates are not guaranteed" pass, while "99.9% uptime SLA included" is refused. The denial must use one of: no, not, never, none, without, cannot, exclude(s/d), excluding, or a negative contraction (isn't, aren't, doesn't, don't, didn't, wasn't, weren't, can't, won't);
   - the offer **audience**. It is fixed when the offer is created, so `POST /api/v1/offers` also refuses a commitment in it (400), and publication re-checks it.

Refusal messages are fixed text plus validated codes or 1-based positions ("dependency 2 …"). Free text is never echoed.

### What "expired" means (Batch 02 §0.5 P1.3 gate)

The gate says unsupported, unapproved or **expired** claims cannot appear in a sales-ready offer. In this implementation:
- A claim expires with its revision. Publishing a newer revision retires the previous one, and archiving retires the published revision. `sales-ready` serves only the offer's current published revision, so a superseded or archived claim returns 409 (OFFER-05, OFFER-07).
- Evidence dated in the future is refused at publication (rule 5), so a typo cannot make a claim look fresh to later age checks.
- **No maximum evidence age is enforced at publication.** A time limit that refuses or withdraws stale claims is a policy value for the owner to set. The P6.2 reply knowledge base already drops claims whose newest evidence is older than 365 days (`app/replies/knowledge.py`, from ADR-032, which is still proposed). Proposed safe default, awaiting owner sign-off: refuse publication when an approved claim's newest evidence is older than the same 365 days.

**Absence of approved prices means `pricing_unavailable`, never a number.**

## State machine and concurrency

| Action | Who | Effect |
|---|---|---|
| `POST /api/v1/offers` | owner, operator | New `draft` offer (`code` unique per org → 409 on duplicate) |
| `POST /api/v1/offers/{id}/revisions` `{expected_version, content}` | owner, operator | New draft revision `n+1`. The previous unpublished draft becomes `retired` |
| `POST /api/v1/offers/{id}/publish` `{revision, expected_version}` | **owner** (+ CSRF) | The draft becomes `published` with approver and timestamps. The previous published revision becomes `retired`. `offer.status = published` |
| `POST /api/v1/offers/{id}/archive` `{expected_version}` | **owner** (+ CSRF) | `offer.status = archived`. The published revision and any draft become `retired`. History is kept. Archived offers accept no further revisions or publication (409) |
| `GET /api/v1/offers`, `GET /api/v1/offers/{id}` | all roles | Observers see only revisions that were actually published |
| `GET /api/v1/offers/{id}/sales-ready` | all roles | See below |

Every change locks the offer row (`SELECT … FOR UPDATE`) and compares `expected_version`. A stale writer gets **409** "Offer was changed by someone else; reload and retry", so two publishers can never produce a mismatched `published_revision_id`. Another organization's offer always looks like **404**.

## Sales-ready projection (the only interface for later generators)

`GET /api/v1/offers/{id}/sales-ready` returns **409** `Offer has no published, sellable revision` unless the offer is `published` and its published revision is in state `published` and belongs to this offer. On success:

```json
{
  "offer_id": "…", "code": "school_fees_pro", "audience": "…",
  "revision_id": "…", "revision": 2, "content_sha256": "…", "capability_version": "…", "published_at": "…",
  "claims": [{"capability_code": "fee_tracking", "summary": "…", "readiness": "available",
              "limitations": [], "evidence_refs": ["internal-demo:fees-2026-10"]}],
  "exclusions": ["…"], "dependencies": ["…"],
  "pricing": {"status": "pricing_unavailable"}
}
```

It contains only approved claims from the published snapshot. Planned, unverified and not-supported capabilities, approval notes and draft content never appear.

### Integration contract for P4 (message drafting) and P6 (conversation replies). Not implemented here.

- Generators and models consume **only** this projection, never `capability_matrix` or drafts.
- Every generated draft records `(revision_id, content_sha256)`. Before sending, P4/P6 must re-read sales-ready and **invalidate** the draft if the offer is archived (409), or if `revision_id` or `content_sha256` no longer match (superseded).
- When `pricing.status` is `pricing_unavailable`, messages must not state or imply any price; price questions are escalated to a human.
- Claims are quoted from `summary` and `limitations` as-is. Generators must not add timelines, integrations, guarantees or capabilities.

## Default seed

`docker compose run --rm --no-deps api python -m app.offers.seed` creates, once, an **unpublished** `school_admin_starter` draft for the single active owner's organization:
- candidate modules `admissions_intake`, `fee_tracking`, `student_records` and `reporting`, all `unverified`;
- nothing approved for sales, no evidence and no prices.

The offer and its starter revision are committed separately. If a run stops between the two, the next run finds a draft offer with no revisions and adds the starter revision. An offer that already has any revision, or is no longer a draft, is left alone.

The seed cannot be published as-is. The owner must add evidence-backed claims in a new revision.

## Rollback

On a disposable database, downgrading one step below migration `0030` restores the organization-only revision pointers and drops the one-published index, and `alembic downgrade 0003` removes the offer tables, the trigger and the additive `users` constraint. On data-bearing databases, published revisions are historical approvals: back up and prefer a forward repair. **Never erase approved revisions** to simplify a deployment.
