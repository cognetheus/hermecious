"""Structured JSON logging with redaction at the boundary.

Every record becomes one JSON line:
    {"ts", "level", "service", "env", "logger", "event", "request_id", "context", "error"}

Our own code logs a stable event name as the message and passes details as
`extra={"context": {...}}`. Context keys outside SAFE_CONTEXT_KEYS are
replaced with "[REDACTED]" (recursively), and every string, including
third-party messages and tracebacks, passes through `scrub_text`.

Database errors are a special case: their text can quote row values
(`DETAIL: Failing row contains (...)`, `invalid input syntax ...: "<value>"`)
and bound parameters, which no pattern can recognise as a message body. A
traceback whose chain holds a psycopg or SQLAlchemy statement error is
therefore rendered with frames and exception classes only; database errors
contribute their SQLSTATE and schema identifiers, never their text.
"""

import json
import logging
import re
import sys
import traceback
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import psycopg
import sqlalchemy.exc

from app.core.request_context import current_request_id

REDACTED = "[REDACTED]"
MAX_STRING = 512
MAX_TRACEBACK = 4000
MAX_DEPTH = 5
MAX_ITEMS = 50

# Context keys whose values may be logged (still scrubbed). Everything else is redacted.
SAFE_CONTEXT_KEYS = frozenset(
    {
        "account_id",
        "attempt",
        "cancelled",
        "claimed",
        "count",
        "dead",
        "dependency",
        "dispatched",
        "duration_ms",
        "error_class",
        "error_code",
        "fact_id",
        "failed",
        "job_id",
        "job_type",
        "method",
        "oldest_due_seconds",
        "path",
        "pending",
        "queue",
        "reason",
        "retry_wait",
        "running",
        "settings",
        "status",
        "status_code",
        "succeeded",
        "undispatched_events",
    }
)

_SCRUBBERS: tuple[tuple[re.Pattern[str], str], ...] = (
    # scheme://user:password@host  ->  scheme://[REDACTED]@host
    (re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^\s/@:]*:[^\s/@]*@"), r"\1" + REDACTED + "@"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer " + REDACTED),
    (
        re.compile(
            # Any key *ending* in a sensitive word, e.g. `hub.verify_token=`, `app_secret:` (P5.2).
            r"(?i)\b([\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|authorization|cookie|set-cookie|session))"
            r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
        ),
        r"\1\2" + REDACTED,
    ),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
    # Phone numbers. Over-redaction is acceptable; a missed number is not.
    # Pakistani mobiles: 03xx / +92 / 92 / 0092, an optional "(0)" trunk, brackets around the
    # mobile code, and space, dash or dot separators inside the subscriber block.
    (
        re.compile(
            r"(?<![\w+])(?:(?:\+|00)?92[\s.-]?(?:\(0\)[\s.-]?)?\(?|\(?0)3\d{2}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"
        ),
        "[REDACTED_PHONE]",
    ),
    # Pakistani landlines and UANs: 0 + 2-4 digit area code + 5-8 digit subscriber (042-35761234,
    # (042) 3576 1234, 021-111-222-333). Not inside decimals, clock times or UUID groups (`...c-0123-4567`).
    (
        re.compile(
            r"(?<![\w+:])(?<!\d\.)(?<![0-9A-Fa-f]-)\(?0[1-9]\d{1,3}\)?[\s-]?\d{2,4}(?:[\s-]?\d{3,4}){1,2}(?![\w:-]|\.\d)"
        ),
        "[REDACTED_PHONE]",
    ),
    # International: "+" or "00", then digits with space, dash, dot or bracket separators.
    (re.compile(r"(?<![\w+])(?<![0-9A-Fa-f]-)(?:\+|00)\(?\d[\d\s().-]{6,18}\d(?!\d)"), "[REDACTED_PHONE]"),
)


def scrub_text(text: str, limit: int = MAX_STRING) -> str:
    for pattern, replacement in _SCRUBBERS:
        text = pattern.sub(replacement, text)
    if len(text) > limit:
        text = text[:limit] + "...[truncated]"
    return text


def redact(value: Any, key: str | None = None, depth: int = 0) -> Any:
    """Allowlist-based redaction of a context value; never raises."""
    if key is not None and key not in SAFE_CONTEXT_KEYS:
        return REDACTED
    if depth >= MAX_DEPTH:
        return REDACTED
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, Mapping):
        items = list(value.items())[:MAX_ITEMS]
        return {str(k): redact(v, str(k), depth + 1) for k, v in items}
    if isinstance(value, list | tuple | set | frozenset):
        return [redact(v, None, depth + 1) for v in list(value)[:MAX_ITEMS]]
    return scrub_text(type(value).__name__)


# psycopg errors carry the server's DETAIL (row values) and input values; SQLAlchemy statement
# errors add the SQL and its parameters. Neither may reach a log line as text.
_DATABASE_ERRORS = (psycopg.Error, sqlalchemy.exc.StatementError)
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}")
_CAUSE = "\nThe above exception was the direct cause of the following exception:\n\n"
_CONTEXT = "\nDuring handling of the above exception, another exception occurred:\n\n"


def _contains_database_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, _DATABASE_ERRORS):
            return True
        pending.extend(e for e in (current.__cause__, current.__context__) if e is not None)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
    return False


def _database_summary(exc: BaseException) -> str:
    """Class, SQLSTATE and schema identifiers of a database error; never its text, SQL or parameters."""
    parts = [f"{type(exc).__module__}.{type(exc).__qualname__}: [database error text withheld]"]
    driver = exc.orig if isinstance(exc, sqlalchemy.exc.StatementError) else exc
    if driver is not exc and driver is not None:
        parts.append(f"driver={type(driver).__module__}.{type(driver).__qualname__}")
    if isinstance(driver, psycopg.Error):
        if driver.sqlstate is not None:
            parts.append(f"sqlstate={driver.sqlstate}")
        diag = driver.diag
        for label, value in (
            ("constraint", diag.constraint_name),
            ("table", diag.table_name),
            ("column", diag.column_name),
        ):
            if value is not None and _IDENTIFIER.fullmatch(value):
                parts.append(f"{label}={value}")
    return " ".join(parts) + "\n"


def format_traceback(exc: BaseException) -> str:
    """`traceback.format_exception`, except that database errors in the chain contribute no text.

    A chain without a database error is formatted unchanged. With one, every link keeps
    its frames and class; other links keep their message (scrubbed by the caller) and
    database links show only `_database_summary`. Exception-group members are not expanded.
    """
    if not _contains_database_error(exc):
        return "".join(traceback.format_exception(exc))
    chain: list[BaseException] = []
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        chain.append(link)
        if link.__cause__ is not None:
            link = link.__cause__
        elif not link.__suppress_context__:
            link = link.__context__
        else:
            link = None
    chain.reverse()  # oldest first, as the interpreter prints it
    out: list[str] = []
    for index, current in enumerate(chain):
        if index:
            out.append(_CAUSE if current.__cause__ is chain[index - 1] else _CONTEXT)
        if current.__traceback__ is not None:
            out.append("Traceback (most recent call last):\n")
            out.extend(traceback.format_tb(current.__traceback__))
        if isinstance(current, _DATABASE_ERRORS):
            out.append(_database_summary(current))
        else:
            out.extend(traceback.format_exception_only(current))
    return "".join(out)


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, environment: str) -> None:
        super().__init__()
        self.service = service
        self.environment = environment

    def format(self, record: logging.LogRecord) -> str:
        try:
            return self._format(record)
        except Exception as exc:  # a log line must never take the process down
            fallback = {"level": "error", "service": self.service, "event": "log.format_error"}
            return json.dumps({**fallback, "error_class": type(exc).__name__})

    def _format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "service": self.service,
            "env": self.environment,
            "logger": record.name,
            "event": scrub_text(record.getMessage()),
        }
        request_id = current_request_id()
        if request_id is not None:
            entry["request_id"] = request_id
        context = getattr(record, "context", None)
        if isinstance(context, Mapping) and context:
            entry["context"] = redact(context)
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            entry["error"] = {
                "class": type(exc).__name__,
                "traceback": scrub_text(format_traceback(exc), MAX_TRACEBACK),
            }
        return json.dumps(entry, ensure_ascii=True, default=str)


def configure_logging(service: str, environment: str, level: str = "INFO") -> None:
    """Route all logging (ours and third-party) through one JSON handler on stdout."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service, environment))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "rq.worker", "alembic"):
        library_logger = logging.getLogger(name)
        library_logger.handlers.clear()
        library_logger.propagate = True
    # Access lines would carry query strings; the API logs its own `http.request` event instead.
    logging.getLogger("uvicorn.access").disabled = True
    for noisy in ("httpx", "httpcore", "sqlalchemy.engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # A broken sink must not print the record (and its data) to stderr.
    logging.raiseExceptions = False
