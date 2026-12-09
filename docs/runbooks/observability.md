# Observability: logs, request IDs and errors

## Log format

The API and the worker write one JSON object per line to stdout. This covers our own events and also uvicorn and Alembic messages.

```json
{"ts": "2026-10-23T07:00:00.123Z", "level": "info", "service": "api", "env": "development",
 "logger": "app.http", "event": "http.request", "request_id": "req_3af1…",
 "context": {"method": "GET", "path": "/health/live", "status": 200, "duration_ms": 0.8}}
```

| Field | Meaning |
|---|---|
| `ts` | UTC, millisecond precision |
| `level` | `debug` / `info` / `warning` / `error` / `critical` (`HERMECIOUS_LOG_LEVEL`; production rejects DEBUG) |
| `service`, `env` | `api` or `worker`; `HERMECIOUS_ENV` |
| `event` | Stable event name for our code (`http.request`, `job.succeeded`, …); scrubbed free text for third-party libraries |
| `request_id` | Correlation ID of the current request or job (absent outside one) |
| `context` | Allowlisted, redacted details |
| `error` | `class` and a scrubbed, truncated traceback, server-side only |

### Events emitted today

| Event | Where | Context |
|---|---|---|
| `app.starting` | API start | — |
| `config.invalid` | API or worker start, then exit 1 | `settings`: names only |
| `http.request` | Every HTTP request | `method`, `path` (no query string), `status`, `duration_ms`, `error_code` if any |
| `http.unhandled_exception` | Unhandled error (500) | `error` block |
| `http.dependency_unavailable` | Driver outage mapped to 503 | `error_class` |
| `health.dependency_unavailable` | Readiness probe failure | `dependency`, `error_class` |
| `worker.started` / `worker.stopped` | Worker loop (`app/jobs/runner.py`, P1.5) start and clean stop | `queue` (`postgres`) on start |
| `worker.database_unavailable` | Claim loop hit a Postgres outage; the worker keeps polling | `error_class` |
| `worker.schema_not_ready` | Tables missing (migrations not applied); no heartbeat until fixed | `reason` |
| `job.succeeded` | Job effect and completion committed | `job_id`, `job_type`, `attempt` |
| `job.failed` | Job attempt failed; retry scheduled or dead-lettered | `job_id`, `job_type`, `attempt`, `error_class`, `status` (`retry_wait` / `dead`) |
| `job.unexpected_error` | Unclassified exception inside a job, logged before `job.failed` | `job_id`, `job_type`, `attempt`, `error` block |
| `job.lease_lost` | Another worker now owns the job; this attempt's effect was rolled back | `job_id`, `job_type`, `attempt` |
| `jobs.metrics` | Periodic queue gauges, all organizations, no payloads | one count per job status, `oldest_due_seconds`, `undispatched_events` |
| `outbox.notify_failed` | Wake-up notification for an outbox event failed; retried with backoff | `error_class` |

Domain modules emit their own stable events (`auth.*`, `account.*`, `offer.*`, `discovery.*`, `whatsapp.*`, `intent.*`). `intent.classify_failed` and `whatsapp.inbox_item_failed` carry an `error` block like `job.unexpected_error`.

The RQ-era `job.started` / `job.finished` events come only from the dormant `app/workers/tracing.py` (ADR-011). The running worker never emits them.

## Redaction rules (`app/core/logging.py`)

1. **Allowlist for context keys.** Only keys in `SAFE_CONTEXT_KEYS` keep their values. Any other key is logged as `"[REDACTED]"`, at every nesting level. Nesting is capped at 5 levels and lists at 50 items. To log a new field, add its key to the allowlist in a reviewed change.
2. **Every string is scrubbed**, including our messages, third-party messages, allowed context values and tracebacks. The scrubber removes:
   - credentials in URLs (`scheme://user:pass@`, including `redis://:pass@`)
   - bearer tokens
   - `password=` / `token:` / `api_key` / `cookie` / `session` style pairs
   - email addresses
   - phone numbers in the shapes people type: Pakistani mobiles (`03xx`, `+92`, `92`, `0092`, an optional `(0)` trunk, brackets around the mobile code, and space, dash or dot separators such as `0300 123 4567` or `0300.123.4567`), Pakistani landlines and UANs (`042-35761234`, `(042) 3576 1234`, `021-111-222-333`) and international numbers starting with `+` or `00` (`+1 (415) 555-0100`). Over-redaction is accepted. Canonical UUIDs, timestamps and decimals are left alone, except that a UUID group shaped like a `03xx` mobile is still redacted.
   
   Strings are truncated at 512 characters, and tracebacks at 4000.
   The same `scrub_text` also cleans free-text review, revoke and approval reasons before they are stored, and the job payload screen refuses any payload string it would change.
3. **Database errors contribute no text.** Postgres error text quotes row values (`DETAIL: Failing row contains (...)`, `invalid input syntax ...: "<value>"`), and SQLAlchemy appends the SQL and its bound parameters. When a traceback's chain contains a psycopg error or a SQLAlchemy statement error, each link keeps its frames and class, but each database link is reduced to `[database error text withheld]` plus `sqlstate`, and `constraint` / `table` / `column` names when the server reports them. Other links keep their scrubbed message. Members of an exception group are not expanded. Both engines (`app/persistence/db.py` and `alembic/env.py`) also set `hide_parameters=True`.
4. **Never logged:** query strings (uvicorn access logs are disabled), request and response bodies, headers, cookies, job payloads (the runner's job context is `job_id`, `job_type` and `attempt` only) and `Settings` values. The `Settings` repr masks URLs.
5. **JSON encoding escapes newlines and quotes,** so a value can never start a forged log line.
6. **The formatter never raises.** An unformattable record becomes `{"event": "log.format_error"}`, and `logging.raiseExceptions = False` stops a broken sink from dumping records to stderr.

When adding logging, log a stable event name and put details in `extra={"context": {...}}` using allowlisted keys. Never interpolate user data into the message.

## Request IDs

- Every HTTP response carries `X-Request-ID`. The same value appears in that request's log lines and in its error envelope.
- A client-supplied `X-Request-ID` is kept only if it matches `[A-Za-z0-9][A-Za-z0-9._-]{7,63}`. Anything else (too long, newlines, quotes, markup) is replaced with a fresh `req_<32 hex>`.
- **Jobs:** `enqueue_job` (`app/jobs/service.py`) stores the caller's request ID in `jobs.correlation_id` (see `docs/contracts/job-outbox.md`). `runner.execute` validates it with the same rule and binds it for exactly one job attempt, or binds a fresh `job_<32 hex>` ID when it is missing or invalid. The context is cleared afterwards, even if the job fails. Every `job.*` line for that attempt carries the ID as `request_id`.

**Tracing a problem:** take `X-Request-ID` from the response, or `request_id` from the error body, then run:

```sh
docker compose logs api worker --no-log-prefix | grep '"request_id": "req_…"'
```

## Error envelope (`app/core/errors.py`)

```json
{"error": {"code": "VALIDATION_ERROR", "message": "Request could not be processed", "request_id": "req_…", "retryable": false}}
```

| Code | Status | Retryable | Raised by |
|---|---|---|---|
| `VALIDATION_ERROR` | 400, 422 (and other 4xx such as 405, keeping their status) | no | `InvalidRequest`, request validation, malformed JSON |
| `UNAUTHENTICATED` | 401 | no | `Unauthenticated` |
| `FORBIDDEN` | 403 | no | `Forbidden` |
| `NOT_FOUND` | 404 | no | `NotFound`, unknown routes |
| `CONFLICT` | 409 | no | `Conflict` |
| `RATE_LIMITED` | 429 | yes | `RateLimited` |
| `DEPENDENCY_UNAVAILABLE` | 503 | yes | `DependencyUnavailable`; any uncaught psycopg/SQLAlchemy operational or Redis connection error |
| `INTERNAL_ERROR` | 500 | no | any other unhandled exception |

Messages are fixed strings: either the defaults above or a developer-written message passed to an `AppError`. Never put user input or exception text in one. `HTTPException.detail` and pydantic error details are deliberately not returned, because they can echo submitted data.

`/health/ready` keeps its own status contract (P0.2). It is a probe, not an error.

## Known limitations

- Next.js (`web`) logs keep Next's own format. They hold no request IDs and no redaction beyond Next's defaults.
- If an exception happens after a response has started streaming, there is nothing left to wrap in an envelope. It is logged and the connection is closed.
- Scrubbing is pattern-based. Unusual secret or phone formats in third-party free text could slip through, which is why our code never interpolates data into messages. Message bodies have no pattern at all: the only defence for them is that our messages never contain them and that database error text is withheld (rule 3). An exception class that copies a database error's text into its own message would defeat rule 3; do not write one.
- `logging.raiseExceptions = False` means a failing log sink drops records silently.
