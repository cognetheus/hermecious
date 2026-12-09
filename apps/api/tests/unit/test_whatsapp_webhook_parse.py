"""P5.2 pure parsing and projection (no database): signed but pathological bodies never raise, and the status
projection is a function of the observation set, not of arrival order (audit G13: F150, F151)."""

import itertools
import json
from collections.abc import MutableMapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.whatsapp import inbox, webhook

NOW = datetime(2026, 10, 29, 7, 0, tzinfo=UTC)
WABA, PHONE = "100000000000001", "200000000000002"


def _ts(minutes_ago: float) -> str:
    return str(int((NOW - timedelta(minutes=minutes_ago)).timestamp()))


def _stop(wamid: str = "wamid.SYNSTOP00001") -> dict[str, Any]:
    return {"from": "920000000101", "id": wamid, "timestamp": _ts(1), "type": "text", "text": {"body": "STOP"}}


def _body(*messages: dict[str, Any], statuses: tuple[dict[str, Any], ...] = ()) -> bytes:
    value = {"metadata": {"phone_number_id": PHONE}, "messages": list(messages), "statuses": list(statuses)}
    return json.dumps(
        {"object": "whatsapp_business_account", "entry": [{"id": WABA, "changes": [{"field": "messages",
                                                                                      "value": value}]}]}
    ).encode()  # fmt: skip


@pytest.mark.parametrize(
    "timestamp",
    [
        "99999999999999",  # year 3170843: ValueError from fromtimestamp
        "-99999999999999",
        "999999999999999999999",  # OverflowError
        "9" * 5000,  # longer than the int-digit limit
        ["1730000000"],
        {"nested": "1730000000"},
        None,
        True,
        1.5e300,
    ],
)
def test_an_unrepresentable_timestamp_quarantines_only_its_item(timestamp: Any) -> None:
    bad = _stop("wamid.SYNBADTS0001") | {"timestamp": timestamp}
    parsed = webhook.parse(_body(_stop(), bad), NOW)
    assert parsed.quarantine_reason is None
    good, poisoned = parsed.items
    assert (good.quarantine, good.normalized["stop_signal"]) == (None, True)  # the sibling STOP survives
    assert (poisoned.quarantine, poisoned.provider_timestamp) == ("timestamp_invalid", None)


def test_a_status_with_an_unrepresentable_timestamp_or_huge_error_code_is_contained() -> None:
    statuses = (
        {"id": "wamid.SYNOUT000001", "status": "failed", "timestamp": "99999999999999"},
        {"id": "wamid.SYNOUT000002", "status": "failed", "timestamp": _ts(1), "errors": [{"code": 10**20}]},
    )
    first, second = webhook.parse(_body(statuses=statuses), NOW).items
    assert first.quarantine == "timestamp_invalid"
    assert (second.quarantine, second.normalized["error_code"]) == (None, None)  # never longer than 16 digits


@pytest.mark.parametrize(
    "raw",
    [
        b"[" * 100_000 + b"]" * 100_000,  # deep nesting, under the body cap: RecursionError
        b'{"object": "whatsapp_business_account", "entry": [' + b"9" * 5000 + b"]}",  # int-digit limit
        b"\xff\xfe",
        b"{not json",
    ],
)
def test_a_pathological_signed_body_is_a_quarantined_envelope_never_an_exception(raw: bytes) -> None:
    assert len(raw) <= webhook.MAX_BODY_BYTES
    parsed = webhook.parse(raw, NOW)
    assert (parsed.items, parsed.quarantine_reason) == ([], "payload_invalid")


def test_a_non_scalar_field_name_is_labelled_not_stringified() -> None:
    nested: Any = "x"
    for _ in range(500):
        nested = [nested]
    raw = json.dumps({"object": "whatsapp_business_account", "entry": [{"id": WABA, "changes": [
        {"field": nested, "value": {"metadata": {"phone_number_id": PHONE}}},
        {"field": None, "value": {"metadata": {"phone_number_id": PHONE}}},
    ]}]}).encode()  # fmt: skip
    first, second = webhook.parse(raw, NOW).items
    assert (first.normalized, first.quarantine) == ({"field": "list"}, "unsupported")
    assert second.normalized == {"field": "None"}  # unchanged for scalars


# --- a stalled body is cut off (F156) -------------------------------------------------------------------------------


def test_a_stalled_webhook_body_is_refused_with_408_before_any_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio  # noqa: PLC0415

    from pydantic import SecretStr  # noqa: PLC0415

    from app.main import create_app  # noqa: PLC0415
    from app.whatsapp import routes  # noqa: PLC0415
    from tests.factories import make_settings  # noqa: PLC0415

    monkeypatch.setattr(routes, "BODY_READ_TIMEOUT_SECONDS", 0.2)
    stored: list[object] = []
    monkeypatch.setattr(inbox, "receive", lambda *a, **k: stored.append(a))
    app = create_app(make_settings(whatsapp_mode="contract_test", whatsapp_app_secret=SecretStr("s" * 32)))
    path = "/api/v1/integrations/whatsapp/webhook"
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1), "server": ("testserver", 80),
    }  # fmt: skip
    chunks = [{"type": "http.request", "body": b'{"object": "whatsapp_', "more_body": True}]
    sent: list[MutableMapping[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if chunks:
            return chunks.pop(0)
        await asyncio.sleep(3600)  # the client stalls mid-body and never disconnects
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    asyncio.run(asyncio.wait_for(app(scope, receive, send), 10))  # finishes well before the outer bound
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert start["status"] == 408 and json.loads(body) == {"error": {"code": "payload_invalid"}}
    assert stored == []


# --- the projection is a pure function of the observation set ------------------------------------------------------

T = NOW


@pytest.mark.parametrize(
    ("observations", "expected"),
    [
        ([("sent", T), ("failed", T + timedelta(seconds=5))], ("failed", None)),  # a late-arriving earlier sent
        ([("failed", T), ("delivered", T + timedelta(seconds=5))], ("delivered", "success_after_failed")),
        ([("delivered", T), ("failed", T + timedelta(seconds=5))], ("delivered", "failed_after_delivered")),
        ([("read", T + timedelta(seconds=3)), ("sent", T + timedelta(seconds=1)),
          ("delivered", T + timedelta(seconds=2))], ("read", None)),
        ([("sent", T), ("delivered", T)], ("delivered", None)),  # one provider second: fixed tie order
        ([("unknown", T + timedelta(seconds=9)), ("delivered", T)], ("delivered", None)),  # unknown never downgrades
        ([("sent", T), ("delivered", T + timedelta(seconds=1)), ("read", T + timedelta(seconds=2)),
          ("failed", T + timedelta(seconds=3))], ("read", "failed_after_delivered")),
    ],
)  # fmt: skip
def test_every_arrival_order_projects_the_same_status_and_conflict(
    observations: list[tuple[str, datetime]], expected: tuple[str, str | None]
) -> None:
    results = {inbox.project_all(list(order)) for order in itertools.permutations(observations)}
    assert results == {expected}


def test_the_old_left_fold_was_order_dependent_and_project_all_is_not() -> None:
    sent, failed = ("sent", T), ("failed", T + timedelta(seconds=5))
    folded = inbox.project(inbox.project("unknown", "failed")[0], "sent")  # processing order failed, then sent
    assert folded == ("sent", "success_after_failed")  # what a left fold in arrival order would have shown
    assert inbox.project_all([failed, sent]) == inbox.project_all([sent, failed]) == ("failed", None)
