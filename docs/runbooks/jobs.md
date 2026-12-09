# Jobs runbook

Contract: [job-outbox.md](../contracts/job-outbox.md). All job state lives in Postgres, so the database is the place to look.

## Health at a glance

```sh
docker compose ps worker                                          # healthy = loop heartbeat + Postgres reachable
docker compose logs worker --no-log-prefix | grep jobs.metrics | tail -1
```

`jobs.metrics` carries `pending`, `running`, `retry_wait`, `succeeded`, `dead`, `oldest_due_seconds` and `undispatched_events`. Owners can also call `GET /api/v1/ops/jobs`.

## Common situations

| Symptom | Meaning | Action |
|---|---|---|
| `oldest_due_seconds` keeps growing | No worker is claiming | Check `docker compose ps worker` and its logs. Start the worker; pending jobs are picked up by polling |
| `undispatched_events` keeps growing | The notification sink (Redis) is down or hanging | Jobs still run via polling with no change in pickup latency (only the worker publishes wake-ups). A hanging Redis costs each loop one socket timeout. Restore Redis; events dispatch on their next backoff |
| Worker `unhealthy` | The loop is stalled or Postgres is unreachable | Run `docker compose exec worker python -m app.workers.healthcheck` to see which. Logs show `worker.database_unavailable` or `worker.schema_not_ready` |
| `worker.schema_not_ready` | Migrations not applied | `docker compose run --rm --no-deps api python -m alembic upgrade head` |
| `dead` jobs | Permanent failure or retries exhausted | Inspect `last_error_class` (see below). Fix the cause, then enqueue a **new** job with a new idempotency key. Dead rows are history; never delete them |

## Inspect (read-only)

```sh
docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "
  SELECT status, count(*) FROM jobs GROUP BY status;
  SELECT id, job_type, attempts, last_error_class, finished_at FROM jobs WHERE status = '\''dead'\'' ORDER BY finished_at DESC LIMIT 20;
  SELECT count(*) FROM outbox_events WHERE dispatched_at IS NULL;"'
```

Payloads are typed and contain no secrets or contact data, but avoid exporting them all the same.

## Error classes

`transient_error`, `upstream_timeout`, `database_unavailable` and `unexpected_error` are retried up to `max_attempts`. `permanent_error`, `invalid_payload` and handler classes such as `account_not_found` go dead immediately. `retries_exhausted` and `lease_expired` mean the retry budget ran out. Messages and tracebacks are never stored, only the class. Look up the worker logs by the job's correlation ID: `docker compose logs worker | grep <request_id>`.

## Do not

- Do not `docker compose down -v`: it deletes the queue together with all data.
- Do not `UPDATE jobs` by hand to re-run work. Enqueue a new job. Fenced leases make hand edits unsafe for running jobs.
- Do not assume a dispatched outbox event means the job ran: `dispatched_at` is notification only.
- Do not add a handler that calls an external service without provider-side idempotency and reconciliation (P5).

## Research runs (P3.1)

A `research_runs` row and its `research.run` job move separately, so they can disagree. The run is what users see; the job row shows what the worker did. Contract: [research.md](../contracts/research.md); decision: [ADR-016](../adr/ADR-016-source-backed-research.md).

| Situation | Meaning | Action |
|---|---|---|
| Run `running`, its job `dead` (often `lease_expired`), `succeeded` or `cancelled` | Orphaned: no worker will finish it | `POST /api/v1/research-runs/{id}/cancel` (owner or operator). It finishes the run as `cancelled` with `partial_reason = worker_lost` |
| Run `running`, its job `running` or `retry_wait` | A worker has it or will retry it | Wait, or cancel: the cancel is cooperative and checked before each source, and a retry after a cancel finishes the run as `cancelled` |
| Run `pending`, its job `dead` | The job died before the handler started | Cancel the run: it becomes `cancelled` (`cancelled_before_start`). Start a **new** run with a new idempotency key once the cause is fixed |
| Run `failed`, `error_code = worker_error` | The last attempt failed with an unclassified error | Read the worker logs by the job's correlation ID, fix the cause, then start a new run |
| Source refused with `live_fetch_not_authorized` | No reviewed, fetch-capable source descriptor exists for that provider (first-party websites have none) | Nothing to do from the app. A live source needs a reviewed descriptor (terms reference, rights policy version, reviewer, review date, `fetch` operation, this environment) added in code through an owner-accepted ADR. Do not edit rows to bypass this |

Never `UPDATE research_runs` or `jobs` by hand to resume a run.

## Rolling back a worker release

Revert the worker image; rows stay. Unknown job types or versions are refused at execution (`invalid_payload`, dead), so nothing runs with the wrong schema. Re-enqueue after rolling forward.
