# ADR-016: Research reads only associated, rights-checked sources by key; deterministic rules propose claims; reviewers create facts

- **Status:** Accepted on 2026-10-25 by owner delegation (the owner instructed "you decide and go ahead" after reviewing the audit; recorded in EXECUTION_LEDGER.md)
- **Date:** 2026-10-24
- **Source:** `OPUS_P3.1_PROMPT.md`; blueprint §4 P3.1. The prompt's `docs/phases/HERMECIOUS_BATCH_05_P3.1-P3.3.md` was **not present** in the repository, so the prompt and blueprint are the specification; see the ledger.

## Decision

### 1. Inputs

A run names 1–5 `source_records` already **associated** with the account:
- through an admitted listing (P2.4 `candidate_account_links`);
- through alias provenance; or
- through an existing fact's source.

There are no URLs, hostnames or queries; the server rejects unknown fields. The account must exist in the caller's organization and not be archived.

### 2. Rights

`ineligibility()` is checked at scheduling, at worker execution (per source), at review and at rendering. It rejects:
- expired provenance;
- unknown or forbidden provider rights, or a URL that fails the P1.2 screen;
- `metadata_only` sources (`metadata_only_no_content`);
- providers without a reviewed, fetch-licensed descriptor (`live_fetch_not_authorized`), such as first-party websites;
- a descriptor that is disabled or wrong for the environment;
- a rights-version mismatch;
- a source whose storage class the descriptor no longer licenses (`storage_class_not_licensed`, or `operation_not_licensed:store_*`), so a narrowed review stops new excerpts, refuses review and withholds stored excerpts at render.

### 3. Fetch

Documents come from a `DocumentFetcher` keyed by `(provider, external_key)`. Only `FixtureDocumentFetcher` exists: synthetic pages for the fixture provider, with no network. **Live website research is not implemented and fails closed** until a source is rights-reviewed under a future ADR. P2.2's pinned egress client would be the only allowed transport.

### 4. Documents

**Refused:**
- compressed bodies (never decompressed, so no compression bombs);
- non-`text/html`/`text/plain` media (PDF, images, SVG);
- bodies over 2 MiB;
- invalid UTF-8;
- bodies with no visible text.

**Normalization:** HTML is reduced to visible text. Scripts, styles, templates, iframes and comments are dropped, and one left unclosed runs to the end of the document. Elements hidden by a `hidden` attribute or an inline `display: none` / `visibility: hidden` style are dropped with their content. Control and bidi characters are removed; NFKC is applied.

**Budgets:** 60 000 normalized characters per run, 30 s per source and 60 s per run. Once the character budget is spent the run stops as `partial` (`char_budget`) and fetches nothing more. Text exists only in memory; observations keep a SHA-256 hash and counts.

### 5. Extraction (`rules-1.0`; `rules-1.1` after the 2026-10-25 audit: "online admission form" only when "online" qualifies the admission)

- **Rules:** sentence-level English and Urdu rules over P1.2 claim types only:
  - admissions process;
  - fee voucher or bank challan process;
  - explicit campus count;
  - public contact *channel* (never the address or number);
  - parent or student portal mentioned;
  - results online.
- **Locators:** each claim has an exact `[start, end)` locator into the normalized text, plus the span's SHA-256.
- **Verification:** an independent verifier re-derives the claim from the span alone.
- **Abstention:** negated statements and instruction-like text are skipped and counted. The rules never assert software, ownership, decision authority or need, and absence produces nothing.
- **Limits:** at most 25 claims per run, counted across every attempt of the run (a retry after a crash adds only what the budget has left).
- **No model:** no ModelGateway is configured, so there is no model path.
- **Not covered:** affiliation and expansion have no P1.2 claim type, so they are not extracted.

### 6. Excerpts

Excerpt text is stored only for `full_allowed` sources (enforced by a database check), with emails and long numbers masked. `derived_only` sources keep the locator and hash only.

### 7. Review

Accept or reject, with a reason, `expected_version` and an idempotency key.
- **Accept** re-checks rights and creates one P1.4 `source_supported` fact with the reviewer's confidence, the source, and the excerpt if stored. If an identical current fact from the same source exists, the claim links to it instead.
- **Concurrency:** racing reviews give one success and one 409.

### 8. Durability

`research.run` v1 job and outbox, committed with the run.
- **Per-source effects** are idempotent: one observation per `(run, source)`, and claims unique on `(observation, type, rule, span)` (`uq_research_claims_span_rule`; the rule was added to the key by migration `0019`).
- **The terminal state** is written under the fenced job completion.
- **Cancellation** is cooperative and checked before each source.
- **Failure handling:** errors retry up to 3 attempts, after which the run is `failed`.

## Amendment (proposed, awaiting owner): claim cap per run, not per account

`OPUS_P3.1_PROMPT.md` says "≤25 claims/account". This ADR, `docs/contracts/research.md` and the code (`ResearchBudget.max_claims`) cap claims **per run**, so repeated runs on one account can accumulate more than 25 open (`proposed`) claims. That is a reinterpretation of the prompt that was not recorded as a conflict (AGENTS.md rule 9).

- **Conflict:** per-account cap (prompt) versus per-run cap (implemented).
- **Safe default proposed:** keep the per-run cap and add an account-level cap of 25 open `proposed` claims, refusing a new run (409) while an account already has 25 unreviewed proposals. Reviewing or rejecting proposals frees capacity; accepted facts are not counted.
- **Not implemented** until the owner chooses, because it changes a documented limit.

## Consequences

- **Real research is BLOCKED** until a website source is reviewed. Fixture runs prove the pipeline only, not that live sites are accessible.
- **Recall is low by design;** unknowns stay unknown.

## Rollback

- **Stop:** stop scheduling runs, or remove the fetcher.
- **Keep:** runs, claims and facts are retained. Facts are corrected through the P1.4 chain.
- **Schema:** downgrade 0010 only on a disposable database.

## Amendment (proposed, awaiting owner; 2026-12-09, audit F080)

Section 6 stored excerpts once, but only the research run view re-checked rights when rendering. The account Evidence view kept showing the copy in `account_facts.evidence_excerpt` after the source's retention TTL lapsed.

- **Render-time withholding (implemented, fail closed):** the account detail (`accounts.service.get_account_with_evidence`, `GET /api/v1/accounts/{id}`) now returns `evidence_excerpt: null` and sets `evidence_excerpt_withheld_reason` in three cases. `source_rights_expired` means the source's `expires_at` has passed. `source_rights_not_permitted` means the provider is off the allowlist or the storage class is no longer `full_allowed`. `source_not_found` means the source is missing. The stale label is kept. The stored row is not changed, because facts are append-only.
- **Not implemented:** a retention job that nulls expired excerpts in `research_claims` and `account_facts`. Rows in `account_facts` are append-only, so purging them needs an owner decision about the append-only trigger.
