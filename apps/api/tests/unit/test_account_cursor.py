"""P1.4 ACCOUNT-08 (pure): every malformed list cursor is a typed InvalidRequest, never an unhandled error."""

import base64
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.accounts.management import decode_cursor, encode_cursor
from app.core.errors import InvalidRequest

DIGEST = "0" * 32
WHEN = "2026-01-01T00:00:00+00:00"
ACCOUNT = str(uuid.UUID(int=7))


def token(payload: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def test_round_trip() -> None:
    when = datetime(2026, 1, 1, tzinfo=UTC)
    assert decode_cursor(encode_cursor(when, uuid.UUID(ACCOUNT), DIGEST), DIGEST) == (when, uuid.UUID(ACCOUNT))


@pytest.mark.parametrize(
    "payload",
    [
        {"v": 1, "u": WHEN, "i": 123, "f": DIGEST},
        {"v": 1, "u": WHEN, "i": [1], "f": DIGEST},
        {"v": 1, "u": WHEN, "i": {"a": 1}, "f": DIGEST},
        {"v": 1, "u": WHEN, "i": None, "f": DIGEST},
        {"v": 1, "u": 20260101, "i": ACCOUNT, "f": DIGEST},
        {"v": 1, "u": [WHEN], "i": ACCOUNT, "f": DIGEST},
        {"v": 1, "u": WHEN, "i": ACCOUNT, "f": 0},
        {"v": 1, "u": WHEN, "i": ACCOUNT, "f": [DIGEST]},
        {"v": 1, "u": WHEN, "i": ACCOUNT},
        {"v": 2, "u": WHEN, "i": ACCOUNT, "f": DIGEST},
        {"v": 1, "u": "2026-01-01T00:00:00", "i": ACCOUNT, "f": DIGEST},  # naive datetime
        {"v": 1, "u": WHEN, "i": "not-a-uuid", "f": DIGEST},
        [1, WHEN, ACCOUNT, DIGEST],
        "a string",
        42,
        None,
    ],
    ids=lambda p: json.dumps(p)[:40],
)
def test_malformed_cursor_payloads_are_invalid_requests(payload: Any) -> None:
    with pytest.raises(InvalidRequest, match="cursor is invalid"):
        decode_cursor(token(payload), DIGEST)


def test_cursor_for_other_filters_is_refused() -> None:
    with pytest.raises(InvalidRequest, match="does not match these filters"):
        decode_cursor(token({"v": 1, "u": WHEN, "i": ACCOUNT, "f": "1" * 32}), DIGEST)
