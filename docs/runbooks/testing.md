# Testing and validation

## One command

```sh
bash scripts/check.sh                   # everything; CI runs exactly this
bash scripts/check.sh --no-integration  # skip the Docker integration tests and the browser e2e (summary says NOT RUN for both)
```

`check.sh` runs every step even after a failure, prints a PASS/FAIL summary and exits non-zero if any step failed. Never treat a run with `NOT RUN` steps as a full pass.

| Step | Command (run by `check.sh`) |
|---|---|
| Repo baseline | `scripts/verify-setup.sh`, `scripts/verify-setup.test.sh`, ShellCheck 0.9.0 on `scripts/*.sh` (pinned image, see below), `docker compose config` |
| API install | `uv sync --locked` (fails if `uv.lock` is stale) |
| API lint, format and types | `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy` (strict) |
| API unit and contract tests | `uv run pytest tests/unit tests/contracts` (no database) |
| Web install | `npm ci` (fails if `package-lock.json` is stale) |
| Web lint, types, tests and build | `npm run lint`, `npm run typecheck` (`next typegen` + `tsc`), `npm test` (Vitest), `npm run build` |
| API integration tests | `scripts/test-integration.sh` |
| Browser e2e | `scripts/test-e2e.sh` (disposable full stack, Playwright Chromium desktop + mobile, restart check). QUALIFY-10 saves screenshots of the Qualification panel, taken after the `contact_now` assessment and after the override, to `apps/web/playwright-report/screenshots/` (gitignored, synthetic data only). Attach them to the ledger evidence for a UI E2E run |

Prerequisites: `uv` 0.7.9, Node 22, Docker with Compose v2, `openssl`, and for the browser e2e also `python3`, `curl` and `npx` (`scripts/test-e2e.sh`). CI (`.github/workflows/ci.yml`, `ubuntu-24.04`) pins `uv` 0.7.9 with Python 3.13, Node 22.23.4 and the Playwright 1.64.1 system dependencies, then runs `bash scripts/check.sh`. Docker, Compose, `openssl`, `python3` and `curl` come from the runner image and are not pinned.

ShellCheck is pinned in `check.sh` itself: it runs the `koalaman/shellcheck:v0.9.0` image by digest (read-only mount, no network), so local runs and CI use the same version. A host `shellcheck` is not used, because versions disagree on codes (0.9 reports SC2317 where 0.10+ reports SC2329). To change the version, update `shellcheck_version` and the digest together in `check.sh`.

## Test layout

| Path | What | Needs |
|---|---|---|
| `apps/api/tests/unit/` | Pure logic: settings and committed configuration, clock, worker health, policies, matchers, extractors, composers, the conversation simulator scenarios | nothing |
| `apps/api/tests/contracts/` | HTTP and schema contracts: health and error envelopes, request correlation, route protection, Alembic owns the schema | nothing |
| `apps/api/tests/integration/` | Real Postgres and Redis: migrations, jobs and outbox, auth, and every feature module's API (accounts through WhatsApp, release and conversations) | the disposable stack |
| `apps/web/tests/` | Web unit and route tests (Vitest) | nothing |
| `apps/web/e2e/` | Playwright browser specs, run by `scripts/test-e2e.sh` | the disposable full stack |

API tests live beside the Python project. A repo-root `tests/` stays reserved for cross-app suites (E2E and evals, from P7 and P10).

## Integration tests and the disposable stack

`scripts/test-integration.sh` creates a throwaway Compose project (`hermecious-test-<time>-<pid>`) from the same `compose.yaml`, using the `test` profile's `api-test` service. Each run gets:
- a fresh random Postgres password and the database `hermecious_test`. The developer `.env` is never read (`--env-file /dev/null`).
- its own network and volume, both removed on exit (`down -v` on that project only).

Concurrent runs do not interfere. Arguments are passed to pytest, for example `bash scripts/test-integration.sh -k migrations -x`.

**Fail-closed guard:** the integration suite aborts (exit 2) before touching any database unless `HERMECIOUS_ENV=test` and `DATABASE_URL` names a database ending in `_test`.

Migration tests create a separate scratch database per test (`hermecious_scratch_<hex>_test`), run Alembic against it in a subprocess, and drop it afterwards.

## Migrations

- Alembic owns the schema. Application code never calls `create_all()`, and a contract test enforces this.
- Revision IDs are sequential (`0001`, `0002`, …), created with `uv run alembic revision -m "<message>" --rev-id 000N` and reviewed by hand. Autogenerate output is never applied unread.
- Every revision must define `downgrade()` and the chain must stay linear (contract tests).
- `alembic/env.py` reads only the validated `DATABASE_URL`. A missing or invalid URL stops it with `refusing to run: ... DATABASE_URL`, with no fallback.
- To apply migrations to the local stack: `docker compose run --rm --no-deps api python -m alembic upgrade head`.

## Time

Code that needs "now" takes a `Clock` (`app/core/clock.py`). Tests use the `clock` fixture: a `FixedClock` at `2026-10-23T07:00Z`, which is 12:00 in `Asia/Karachi` (`BUSINESS_TZ`). Instants are always timezone-aware UTC (ruff `DTZ` rules), so results do not depend on the host timezone. Never `sleep` to make time pass in a test; use `clock.advance(...)`.

## Writing tests

- pytest runs with `--strict-markers --strict-config` and turns warnings into errors.
- Never put secrets in assertion expressions: pytest prints the values. Pass database URLs as SQLAlchemy `URL` objects, whose repr masks the password.
- Do not suppress or skip a failing test to make CI green.
