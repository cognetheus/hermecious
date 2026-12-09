"""P5.1 contract: the blueprint's `DeliveryUpdate` and `IncomingMessage` refuse unknown fields, unbounded or
malformed ids, a raw phone number as the sender, naive timestamps and unknown enums (audit G13: F142)."""

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from app.whatsapp.contracts import DeliveryUpdate, IncomingMessage

NOW = datetime(2026, 10, 29, 7, 0, tzinfo=UTC)
DIGEST = "a" * 64
KEY = "b" * 64


def update(**over: Any) -> DeliveryUpdate:
    base: dict[str, Any] = {
        "provider_message_id": "wamid.SYNOUT000001", "phone_number_id": "200000000000002", "status": "delivered",
        "provider_timestamp_utc": NOW, "error_code": None, "dedupe_key": KEY,
    }  # fmt: skip
    return DeliveryUpdate(**(base | over))


def incoming(**over: Any) -> IncomingMessage:
    base: dict[str, Any] = {
        "provider_message_id": "wamid.SYN0000000001", "phone_number_id": "200000000000002",
        "sender_identity_ref": DIGEST, "provider_timestamp_utc": NOW, "kind": "text", "safe_content_ref": None,
        "dedupe_key": KEY,
    }  # fmt: skip
    return IncomingMessage(**(base | over))


def test_valid_instances_are_accepted_and_frozen() -> None:
    assert update(error_code="131026").error_code == "131026"
    message = incoming()
    with pytest.raises(ValidationError):
        message.kind = "image"


@pytest.mark.parametrize(
    "over",
    [
        {"unexpected": "x"},
        {"provider_message_id": ""},
        {"provider_message_id": "x" * 257},
        {"provider_message_id": "wamid with spaces"},
        {"phone_number_id": "../../evil"},
        {"phone_number_id": "abc"},
        {"status": "deleted"},
        {"provider_timestamp_utc": datetime(2026, 10, 29, 7, 0)},  # noqa: DTZ001  # naive
        {"error_code": "12345678901234567"},
        {"error_code": "abc"},
        {"dedupe_key": ""},
        {"dedupe_key": "not-a-sha256"},
    ],
)
def test_delivery_update_refuses(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        update(**over)


@pytest.mark.parametrize(
    "over",
    [
        {"unexpected": "x"},
        {"provider_message_id": "x" * 1_000_000},
        {"phone_number_id": "../../evil"},
        {"sender_identity_ref": "+923001234567"},  # a raw E.164 number is never an identity reference
        {"sender_identity_ref": "923001234567"},
        {"sender_identity_ref": "A" * 64},
        {"provider_timestamp_utc": datetime(2026, 10, 29, 7, 0)},  # noqa: DTZ001  # naive
        {"kind": "sticker"},
        {"safe_content_ref": ""},
        {"safe_content_ref": "x" * 257},
        {"dedupe_key": ""},
    ],
)
def test_incoming_message_refuses(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        incoming(**over)
