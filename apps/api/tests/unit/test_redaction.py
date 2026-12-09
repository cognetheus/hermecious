"""A6/A8: secrets and personal data never reach log output; log lines cannot be forged."""

import json
import logging
import traceback
from collections.abc import Callable
from typing import Any

import psycopg
import psycopg.errors
import pytest
import sqlalchemy.exc

from app.core.logging import REDACTED, JsonFormatter, redact, scrub_text

Logs = Callable[[], list[dict[str, Any]]]

SEEDED = {
    "password": "hunter2-pass-value",
    "api_key": "sk-test-api-key-value-0123456789",
    "cookie": "hermecious_session=cookie-value-abc",
    "db_url": "postgresql://app:db-pass-value@postgres:5432/app",
    "phone": "+92 300 1234567",
    "message_body": "Assalam o alaikum, my number is 03001234567",
    "email": "principal@school.example",
}
SECRET_VALUES = [
    "hunter2-pass-value",
    "sk-test-api-key-value-0123456789",
    "cookie-value-abc",
    "db-pass-value",
    "300 1234567",
    "03001234567",
    "principal@school.example",
    "Assalam",
]


def test_nested_context_redacts_every_seeded_value(json_logs: Logs) -> None:
    context = {
        "status": 200,
        "nested": {"headers": {"authorization": "Bearer abc.def.ghi", **SEEDED}},
        "items": [SEEDED, {"deeper": [SEEDED]}],
        **SEEDED,
    }
    logging.getLogger("test").info("test.event", extra={"context": context})
    [entry] = json_logs()
    text = json.dumps(entry)
    for value in SECRET_VALUES:
        assert value not in text
    assert entry["context"]["status"] == 200
    assert entry["context"]["password"] == REDACTED
    assert entry["context"]["nested"] == REDACTED


def test_allowed_keys_still_have_their_strings_scrubbed(json_logs: Logs) -> None:
    logging.getLogger("test").info(
        "test.event",
        extra={"context": {"reason": "connect to postgresql://u:db-pass-value@h/db failed for +92 300 1234567"}},
    )
    [entry] = json_logs()
    assert entry["context"]["reason"] == "connect to postgresql://[REDACTED]@h/db failed for [REDACTED_PHONE]"


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        ("could not connect to postgresql://app:db-pass-value@postgres/app", "db-pass-value"),
        ("Authorization: Bearer eyJhbGciOi.payload.sig", "eyJhbGciOi"),
        ("password=hunter2-pass-value user=app", "hunter2-pass-value"),
        ("token: 'tok-value-123'", "tok-value-123"),
        ("Cookie: hermecious_session=sess-value", "sess-value"),
        ("reply from 0300-1234567 and +923001234567", "1234567"),
        ("contact admissions@school.example", "admissions@school.example"),
        ("international +44 20 7946 0958", "7946"),
        # F013/F130: formats people actually type, which the first scrubber missed.
        ("call 0300 123 4567", "123 4567"),
        ("call 0300-123-4567", "123-4567"),
        ("call 0300.123.4567", "123.4567"),
        ("call 0092 300 1234567", "1234567"),
        ("call (0300) 1234567", "1234567"),
        ("call +92 (0)300 1234567", "1234567"),
        ("call +92 (300) 1234567", "1234567"),
        ("call +92-300-123-4567", "123-4567"),
        ("office 042-35761234", "35761234"),
        ("office 042 3576 1234", "3576 1234"),
        ("office (042) 35761234.", "35761234"),
        ("UAN 021-111-222-333", "222-333"),
        ("office 0092 42 35761234", "35761234"),
        ("US office +1 (415) 555-0100", "555-0100"),
    ],
)
def test_free_text_messages_are_scrubbed(text: str, leak: str, json_logs: Logs) -> None:
    logging.getLogger("thirdparty.lib").warning(text)
    [entry] = json_logs()
    assert leak not in entry["event"]
    assert "[REDACTED" in entry["event"]


@pytest.mark.parametrize(
    "text",
    [
        "2026-12-09T10:00:05.123456+00:00",
        "2026-12-09 10:00:00",
        "took 0.123456 s",
        "version 1.0.12345",
        "account 3f1e2d4c-0000-4000-8000-000000000001",
        "job 01234567-0123-4567-0123-012345678901",
        "meta phone_number_id 106540352242922",
        "count=1234567",
    ],
)
def test_identifiers_and_times_are_not_mistaken_for_phone_numbers(text: str) -> None:
    """Broader phone patterns must not eat UUIDs (job_id in every job log line), timestamps or decimals."""
    assert scrub_text(text) == text


def test_percent_args_are_scrubbed_after_formatting(json_logs: Logs) -> None:
    logging.getLogger("thirdparty.lib").error("connecting to %s", "redis://:redis-pass-value@redis:6379/0")
    [entry] = json_logs()
    assert "redis-pass-value" not in entry["event"]


def test_exception_tracebacks_are_scrubbed(json_logs: Logs) -> None:
    try:
        raise RuntimeError("failed with postgresql://app:db-pass-value@postgres/app")
    except RuntimeError:
        logging.getLogger("test").exception("test.failed")
    [entry] = json_logs()
    assert entry["error"]["class"] == "RuntimeError"
    assert "db-pass-value" not in entry["error"]["traceback"]
    assert "postgresql://[REDACTED]@postgres/app" in entry["error"]["traceback"]


BODY = "SENTINEL-BODY Assalam o alaikum, fee details please"


def _database_failure(driver_error: psycopg.Error) -> sqlalchemy.exc.DBAPIError:
    """Raise and catch a driver error wrapped the way SQLAlchemy wraps it, with the body as a bound parameter."""
    try:
        try:
            raise driver_error
        except psycopg.Error as orig:
            raise sqlalchemy.exc.DBAPIError.instance(
                "INSERT INTO draft_revisions (body_text) VALUES (%(body_text)s)",
                {"body_text": BODY},
                orig,
                psycopg.Error,
            ) from orig
    except sqlalchemy.exc.DBAPIError as wrapped:
        return wrapped


@pytest.mark.parametrize(
    ("driver_error", "sqlstate"),
    [
        (
            psycopg.errors.CheckViolation(
                'new row for relation "draft_revisions" violates check constraint "ck_body_length"\n'
                f"DETAIL:  Failing row contains (1, {BODY[:60]})."
            ),
            "23514",
        ),
        (psycopg.errors.InvalidTextRepresentation(f'invalid input syntax for type integer: "{BODY}"'), "22P02"),
        (
            psycopg.errors.NotNullViolation(f"null value ...\nDETAIL:  Failing row contains ({BODY[:60]}, null)."),
            "23502",
        ),
    ],
)
def test_database_error_tracebacks_carry_no_row_values_or_parameters(
    driver_error: psycopg.Error, sqlstate: str, json_logs: Logs
) -> None:
    """F012: driver DETAIL lines and SQLAlchemy [parameters] quote message bodies; neither is logged."""
    wrapped = _database_failure(driver_error)
    assert BODY[:40] in "".join(traceback.format_exception(wrapped))  # the leak this test guards against
    logging.getLogger("app.http").error("http.unhandled_exception", exc_info=wrapped)
    [entry] = json_logs()
    logged = json.dumps(entry)
    assert "SENTINEL-BODY" not in logged and "Assalam" not in logged
    assert "[parameters" not in logged and "DETAIL" not in logged and "INSERT INTO" not in logged
    trace = entry["error"]["traceback"]
    assert entry["error"]["class"] == type(wrapped).__name__
    assert f"sqlstate={sqlstate}" in trace and "[database error text withheld]" in trace
    assert f"psycopg.errors.{type(driver_error).__name__}" in trace
    assert "direct cause" in trace and "_database_failure" in trace  # frames and chain shape survive


def test_application_error_raised_while_handling_a_database_error_keeps_its_own_message(json_logs: Logs) -> None:
    wrapped = _database_failure(psycopg.errors.CheckViolation(f"DETAIL:  Failing row contains ({BODY})."))
    try:
        try:
            raise wrapped
        except sqlalchemy.exc.DBAPIError:
            raise RuntimeError("draft store failed for postgresql://u:db-pass-value@h/db") from None
    except RuntimeError as first:
        suppressed = first
    try:
        try:
            raise wrapped
        except sqlalchemy.exc.DBAPIError:
            raise RuntimeError("draft store failed")  # noqa: B904  # implicit context is the case under test
    except RuntimeError as second:
        implicit = second
    group = ExceptionGroup("batch failed", [wrapped])
    logger = logging.getLogger("app.jobs")
    for logged in (suppressed, implicit, group):
        logger.error("job.unexpected_error", exc_info=logged)
    entries = json_logs()
    assert "SENTINEL-BODY" not in json.dumps(entries)
    assert "db-pass-value" not in json.dumps(entries)
    # `from None` hides the database link; the application error keeps its (scrubbed) message.
    assert "draft store failed for postgresql://[REDACTED]@h/db" in entries[0]["error"]["traceback"]
    assert "psycopg" not in entries[0]["error"]["traceback"]
    assert "another exception occurred" in entries[1]["error"]["traceback"]
    assert "RuntimeError: draft store failed" in entries[1]["error"]["traceback"]
    assert "sqlstate=23514" in entries[1]["error"]["traceback"]
    assert "ExceptionGroup: batch failed" in entries[2]["error"]["traceback"]


def test_production_engine_hides_bound_parameters() -> None:
    from app.persistence.db import make_engine  # noqa: PLC0415

    engine = make_engine("postgresql://app:unused@localhost:5432/app")
    try:
        assert engine.hide_parameters is True
    finally:
        engine.dispose()


def test_newlines_cannot_forge_a_second_log_line(json_logs: Logs) -> None:
    forged = 'ok\n{"level":"info","event":"auth.login_succeeded","service":"api"}'
    logging.getLogger("test").info(forged, extra={"context": {"reason": forged}})
    lines = json_logs()
    assert len(lines) == 1
    assert lines[0]["event"].startswith("ok\n")


def test_oversized_and_deep_values_are_bounded() -> None:
    assert scrub_text("x" * 10_000).endswith("...[truncated]")
    assert len(scrub_text("x" * 10_000)) < 600
    deep: dict[str, Any] = {"status": 1}
    for _ in range(10):
        deep = {"status": deep}
    assert "REDACTED" in json.dumps(redact(deep))
    many = {"status": list(range(1_000))}
    assert len(redact(many)["status"]) == 50


def test_unserializable_and_hostile_objects_do_not_break_logging(json_logs: Logs) -> None:
    class Hostile:
        def __repr__(self) -> str:
            raise RuntimeError("boom")

        def __str__(self) -> str:
            raise RuntimeError("boom")

    logging.getLogger("test").info("test.event", extra={"context": {"status": Hostile()}})
    [entry] = json_logs()
    assert entry["context"]["status"] == "Hostile"


def test_entry_has_contract_fields(json_logs: Logs) -> None:
    logging.getLogger("app.test").info("test.event")
    [entry] = json_logs()
    assert set(entry) >= {"ts", "level", "service", "env", "logger", "event"}
    assert entry["ts"].endswith("Z")
    assert entry["level"] == "info"


def test_formatter_never_raises() -> None:
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "%s %s", ("only-one",), None)
    line = json.loads(JsonFormatter("api", "test").format(record))
    assert line["event"] == "log.format_error"


def test_keys_ending_in_a_sensitive_word_are_redacted() -> None:
    """P5.2: Meta's challenge query (`hub.verify_token=`) and `app_secret:` style keys never reach a log line."""
    from app.core.logging import scrub_text  # noqa: PLC0415

    line = scrub_text("GET /webhook?hub.mode=subscribe&hub.verify_token=s3cr3t-v&hub.challenge=1 app_secret: s3cr3t-a")
    assert "s3cr3t-v" not in line and "s3cr3t-a" not in line and "hub.challenge=1" in line
