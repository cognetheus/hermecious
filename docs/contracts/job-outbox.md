# Jobs and outbox contract (P1.5)

Decision record: [ADR-011](../adr/ADR-011-postgres-jobs-and-outbox.md). Code: `apps/api/app/jobs/{models,registry,service,runner,routes}.py`, `apps/api/app/workers/worker.py`. Migration `0006`.

## Producer API (inside the caller's transaction, never commits)

```python
enqueue_job(db, *, organization_id, environment, job_type, schema_version, payload, idempotency_key,
            clock, available_at=None) -> JobReceipt(job_id, status, created)
record_outbox_event(db, *, organization_id, aggregate_type, aggregate_id, event_type, event_version,
                    payload, idempotency_key, clock) -> event_id
```

- **Atomicity:** the caller's commit makes the domain change, the job and its `job.enqueued` outbox event durable together. A rollback leaves none of them.
- **Idempotency:** `(organization_id, job_type, idempotency_key)`, where the key matches `[A-Za-z0-9._:-]{1,200}`.
  - An exact replay (same canonical payload digest and schema version) returns the **same receipt** with `created=False` and writes no second event.
  - The same key with a different payload or version gives `Conflict` (409).
  - Concurrent identical enqueues produce one row.
- **Correlation:** `correlation_id` is the request ID at enqueue time. The runner binds it, after validation, while the job runs, so logs correlate HTTP and worker activity.

### HTTP producer

`POST /api/v1/accounts/{id}/snapshots` (owner or operator, with CSRF) requires an `Idempotency-Key` header. It returns **202** `{job_id, status, created}`.
- Writes the audit `account.snapshot_requested`, the job and the outbox event in one transaction.
- Replays return the same receipt; a key reused for another account gives 409; a missing or malformed key gives 422.
- Another organization's account gives 404.

`GET /api/v1/jobs/{id}` (any role, organization-scoped) returns status, attempts, timestamps and `last_error_class`, **never the payload**. `GET /api/v1/ops/jobs` (**owner**) returns per-organization counts by status, the oldest due age, the undispatched-event count and the last 50 dead jobs.

## Registry (the only executable work)

| `job_type` | version | payload | environments | effect |
|---|---|---|---|---|
| `diagnostic.noop` | 1 | `{note?: ≤100 chars}` | development, test | none |
| `account.audit_snapshot` | 1 | `{account_id: uuid}` | all | inserts one `account_audit_snapshots` row (version and fact counts) with `UNIQUE(organization_id, job_id)`; another organization's account gives permanent `account_not_found` |
| `research.run` | 1 | `{run_id: uuid}` | all | runs one P3.1 research run; max 3 attempts. See [research.md](research.md) and [ADR-016](../adr/ADR-016-source-backed-research.md) |
| `discovery.run` | 1 | `{run_id: uuid}` | all | runs one P2.4 discovery run; max 3 attempts. See [source-adapters.md](source-adapters.md) (section "Discovery runs and admission") and [ADR-015](../adr/ADR-015-discovery-runs-and-admission.md) |
| `provider_inbox.process` | 1 | `{connection_id: uuid}` | all | processes signed inbound webhook items (receives facts, never sends); max 5 attempts. See [whatsapp.md](whatsapp.md) and [ADR-027](../adr/ADR-027-signed-webhook-inbox.md) |
| `inbox.rebuild` | 1 | `{connection_id: uuid}` | all | recomputes inbox threads from the immutable source tables (reads only, never sends); max 3 attempts. See [whatsapp.md](whatsapp.md) and [ADR-029](../adr/ADR-029-read-only-inbox-and-sealed-inbound-text.md) |
| `intent.classify` | 1 | `{connection_id: uuid}` | all | classifies signed inbound messages lacking an observation for the current classifier version (labels for human review only); max 3 attempts. See [whatsapp.md](whatsapp.md) and [ADR-031](../adr/ADR-031-intent-observations-for-human-review.md) |
| `simulation.run` | 1 | `{run_id: uuid}` | all | one zero-egress simulator dry run (can never send); max 3 attempts. See [simulations.md](simulations.md) and [ADR-024](../adr/ADR-024-zero-egress-simulator.md) |
| `conversation.auto_reply` | 1 | `{proposal_id: uuid}` | development, test | approve-or-skip one draft and pass it through the dispatch fence with the simulation transport; max 1 attempt; never retried. Enqueued only while `HERMECIOUS_AUTO_REPLIES=simulation` and an owner-enabled control exists. See [whatsapp.md](whatsapp.md) (P6.5) and [ADR-035](../adr/ADR-035-simulated-auto-replies.md) (proposed) |

`diagnostic.noop` and `account.audit_snapshot` allow 3 and 5 attempts respectively. "All" means development, test and production. The code (`apps/api/app/jobs/registry.py`, `REGISTRY`) is the authority; this table must change with it.

Enqueue is refused (400) for an unknown type or version (class names and function paths have no meaning), a disallowed environment, invalid or extra fields, a payload over 16 KiB, credential-named fields, or values containing credentials, emails or phone numbers.

## Lifecycle

```text
pending ──claim──▶ running ──handler + fenced complete (final tx)──▶ succeeded
   ▲                  │  ▲
   │ backoff          │  └─ renew_lease (keep_alive between steps, ADR-025)
   └──────────────────┤
                      ├─ transient error, attempts < max ──▶ retry_wait ──due──▶ (claimable)
                      ├─ permanent error / invalid payload ──▶ dead (error class)
                      ├─ transient, attempts exhausted ──▶ dead (retries_exhausted)
                      ├─ lease lost (renewal or completion refused) ──▶ outcome lease_lost; the new owner's result stands
                      └─ lease expired ──▶ reclaimed (attempts+1) or dead (lease_expired)
```

- **Claim:** `FOR UPDATE SKIP LOCKED`, **one job at a time, immediately before it runs**, up to 5 per loop iteration. `attempts+1`, a new `lease_token` and a 60s lease, all from **DB time**. Claiming a batch up front would let the queued jobs' leases expire behind a long first job, so another worker would reclaim them while this one still ran them with stale tokens.
- **Lease renewal (ADR-025):** the runner gives each handler `JobContext.renew_lease`, a fenced heartbeat in its own short transaction (`lease_expires_at = now + 60s WHERE lease_token = :token AND status = 'running'`). Long handlers call `registry.keep_alive(ctx)` between steps. If the lease was taken over, `keep_alive` raises `LeaseLostError` (error class `lease_lost`); the handler stops and `fail_job`, being fenced, changes nothing.
- **Fencing:** `complete_job` and `fail_job` require the current `lease_token`. A stale worker gets `LeaseLost` or `None` (outcome `lease_lost`), and its open transaction rolls back. Anything a handler had **already committed** mid-run stays; see the guarantees below.
- **Backoff:** `2s·2^(attempt−1)`, capped at 5 min, with ±20% jitter.
- **Error taxonomy** (`last_error_class` only; messages and tracebacks never reach the DB): `transient_error`, `upstream_timeout`, `database_unavailable`, `unexpected_error`, `lease_lost` (retryable, bounded), `permanent_error`, `invalid_payload`, handler-specific permanent classes (e.g. `account_not_found`), `retries_exhausted`, `lease_expired`.

## Outbox

- **Undispatched events** (`dispatched_at IS NULL AND next_attempt_at <= now`) are leased for 30s with `SKIP LOCKED` and delivered to the sink.
- **Success:** `dispatched_at` and `dispatch_sink` are set, where the sink is `redis` or `none`. **This means only that the notification was delivered**; job state is tracked separately.
- **Failure:** `attempts+1`, `last_error_class = sink_unavailable`, and `next_attempt_at` backs off exponentially. Events are never dropped.
- **The first failure ends the batch.** The rest of the leased batch is released untouched (no attempt counted) for a later loop. A Redis that accepts connections but never answers therefore costs one socket timeout per loop, not one per event.
- **A crashed publisher's** lease expires after 30s and another publisher takes over. Duplicate notifications are harmless: consumers dedupe by event UUID, and a wake-up is idempotent.
- **The Redis sink** pushes only the event UUID onto `hermecious:jobs:wake` (trimmed to 1000), never payloads.

## Worker process

`python -m app.workers` (Compose service `worker`) loops: claim and execute jobs one at a time, publish the outbox (after the jobs, so a slow sink never delays claims), write the heartbeat, then wait on `BLPOP` (Redis) or sleep 2s (poll). It logs `jobs.metrics` (counts, oldest due age, undispatched events) every 30s.

Each job runs with its `correlation_id` bound as the log `request_id` (validated; a missing or unsafe value becomes a fresh `job_…` ID) and unbound afterwards. `job.succeeded`, `job.failed` and `job.lease_lost` carry `job_id`, `job_type`, `attempt` and `duration_ms`.

**Pickup latency.** Only the worker loop publishes outbox events; producers do not notify after their commit. An idle worker blocked in `BLPOP` is therefore woken only by another worker's publish or by its own timeout, so pickup latency is up to the 2s poll interval **whether or not Redis is up**. Redis wake-ups currently give no latency benefit beyond waking other idle workers.

The health check (`python -m app.workers.healthcheck`) passes only when the **loop heartbeat is under 60s old and Postgres is reachable**. A Redis outage does not affect it: a refused connection fails fast, and a hanging Redis costs at most one socket timeout (10s) in the publish step and one in the `BLPOP` wait per loop. Before migrations exist, the loop waits **without** heartbeating (`worker.schema_not_ready`).

## Guarantees and non-guarantees

- **Guaranteed:** a committed job is never lost, whether the producer crashes before notification, Redis is down, or the worker crashes. Each job is claimed by at most one live lease at a time.
- **Local DB effects happen once logically, by one of two mechanisms:**
  - handlers that write only in the runner's final transaction (`diagnostic.noop`, `account.audit_snapshot`) get it from the single transaction: the effect and the fenced completion commit together, and a stale owner's effect rolls back;
  - handlers that **commit progress mid-run** (`discovery.run`, `research.run`, `simulation.run`, `provider_inbox.process`, `inbox.rebuild`, `intent.classify`) do not get it from that transaction. A rerun after a crash or a lost lease repeats their handler, and each relies on its own idempotency keys and unique constraints (for example one research observation per `(run, source)`, inbound messages unique on the provider message id) so the rerun does not duplicate rows.
- **Not guaranteed:** exactly-once execution of handler code (it is at-least-once). **No exactly-once for external side effects.** Future adapters must use provider idempotency keys and reconciliation (P5).

## Operations

See [docs/runbooks/jobs.md](../runbooks/jobs.md).
