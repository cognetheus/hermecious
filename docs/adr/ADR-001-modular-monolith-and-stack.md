# ADR-001: Modular monolith with a separate worker, and the approved MVP stack

- **Status:** Accepted by the owner on 2026-10-23.
- **Date:** 2026-10-23
- **Source:** `docs/HERMECIOUS_EXECUTION_BLUEPRINT_v1.md` §1 (Technical baseline) and §11 (Initial ADR log)

## Context

Hermecious is a self-hosted, single-organization sales operations product. One operator runs it on one private VPS. Its correctness depends on transactional guarantees that cross several concerns, such as consent and suppression checks, idempotent sends, owner locks and audit trails. Splitting those concerns across network boundaries would add failure modes such as partial commits, dual writes and distributed retries. A one-operator deployment gains nothing from that split.

## Decision

1. **Architecture.** Hermecious is a modular monolith. It has a single FastAPI application and a single background worker. The worker runs as a separate process but shares the same codebase and database. There are no microservices.
2. **Runtime boundaries.** Requests flow `web UI -> FastAPI -> domain application services -> PostgreSQL`. Application services enqueue jobs atomically with domain transactions through a transactional outbox. The worker dispatches those jobs and is the only caller of source, model and messaging adapters. Provider callbacks go through a verified webhook receiver, which stores a durable inbound event for the inbox processor.
3. **AI authority boundary.** The LLM cannot write database records or send messages. It returns strictly typed recommendations. Deterministic application policy decides every state transition and authorizes every external side effect.
4. **Module layout.** Modules live under `apps/api/app/{api,auth,core,domain,services,adapters,persistence,workers}` and `apps/web/`. A directory is created only by the subphase that first puts code in it. Empty architecture is never scaffolded.
5. **Approved MVP stack:**

   | Layer | Choice |
   |---|---|
   | UI | Next.js + TypeScript |
   | API | Python FastAPI + Pydantic |
   | Persistence | PostgreSQL + SQLAlchemy 2 + Alembic (PostgreSQL is the system of record) |
   | Background | Redis + one Python worker library: Dramatiq **or** RQ, chosen by a later ADR |
   | AI | Provider-neutral ModelGateway (Ollama/local or an authorized hosted model), schema-checked outputs |
   | Data retrieval | Allowed source adapters with rights metadata; optional self-hosted SearXNG |
   | Messaging | Official WhatsApp Business Platform adapter; simulator first |
   | Auth | Session-based admin auth, Argon2id, secure cookies |
   | Operations | Docker Compose + reverse proxy with HTTPS on one VPS |
   | Tests | pytest, mypy, ruff, Playwright, Vitest, contract fixtures |

6. **Explicitly excluded until a new ADR justifies them:** Qdrant, Neo4j, Kafka, Kubernetes, multi-agent chat swarms, a browser automation farm, distributed workflow orchestration, microservices, vector search and RAG. PostgreSQL full-text search is the default for the offer catalog.

## Consequences

- Domain invariants such as suppression, ownership and idempotency can be enforced in a single database transaction.
- One deployable plus one worker keeps operations within reach of a single operator on one VPS.
- The API and worker scale together. That is acceptable at pilot volume. Revisit this only when measurements show contention.
- Module boundaries hold by convention and review, not by process isolation, so code review must reject cross-module shortcuts.

## Open decisions (not decided by this ADR)

- Worker library choice (Dramatiq vs RQ): needs its own ADR before the worker is built (P0.2). *Since settled:* [ADR-009](ADR-009-worker-mechanism-rq.md) chose RQ, and [ADR-011](ADR-011-postgres-jobs-and-outbox.md) replaced its runtime role with a Postgres-authoritative job runner.
- ADR-002 to ADR-008 in blueprint §11 are not yet written or accepted.

## Rollback

This ADR adds documentation only. To revert it, mark the status `Superseded` with a link to the replacement ADR. Do not delete it.

## Amendment (proposed, awaiting owner) — 2026-12-09

This section records where the code has drifted from Decisions 2 and 4. It is **not accepted**: the Status line above is unchanged, and Decisions 2 and 4 stay binding as written until the owner accepts this amendment or a replacement ADR. It changes no behaviour.

1. **Module layout (Decision 4) as built.** Code is organised as feature packages under `apps/api/app/<feature>/` (`accounts`, `approvals`, `campaigns`, `contacts`, `conversations`, `discovery`, `drafts`, `egress`, `eligibility`, `evaluation`, `inbox`, `intent`, `offers`, `qualification`, `release`, `replies`, `research`, `resolution`, `signals`, `simulations`, `whatsapp`). Each package holds its own models, service, routes and adapters. The shared packages are `api`, `auth`, `core`, `jobs`, `persistence` and `workers`. There are no `domain/`, `services/` or `adapters/` directories. The layout was first chosen in P1.2 (`app/accounts/`, "consistent with `app/auth/`"; recorded only in `EXECUTION_LEDGER.md`). The proposal is to make this feature-package layout the decision, keeping the rule that a directory is created only by the subphase that first puts code in it.
2. **Messaging adapter calls outside the worker (Decision 2).** Source adapters are called only from worker jobs, as Decision 2 says. The WhatsApp messaging adapter is also called synchronously from owner-initiated API requests, on these guarded paths only:
   - P5.3 test send (ADR-028): `POST /api/v1/integrations/whatsapp/test-sends/{id}/confirm` → `app/whatsapp/test_sends.py` `confirm` → `send_template`; template sync → `list_templates`.
   - P5.5 pilot send (ADR-030): `POST /api/v1/release/whatsapp/pilot-sends/{id}/confirm` → `app/release/pilot.py` `confirm` → `list_templates`, then `send_template`, behind the deploy-time live gate.
   - P5.5 production catalog sync (ADR-030): `app/release/service.py` `sync_production_catalog` → `list_templates` (a read-only client).

   The direction for these paths is Batch 08 §P5.3 ("No P1.5 generic `send_message` worker; P5.3 test send is a guarded, explicit operator-only command"). ADR-028 and ADR-030 are themselves still proposed. The proposal is to record these owner-confirmed paths as the only exception to "the worker is the only caller of … messaging adapters". Any new path still needs its own ADR, and no job, campaign or automated reply may call the messaging adapter.
3. **Side note.** ADR-028 §1 says `app/whatsapp/test_sends.py` is the only caller of `send_template`; since P5.5, `app/release/pilot.py` calls it too.

**Owner question:** accept this amendment as written, or ask for a replacement ADR that supersedes Decisions 2 and 4?
