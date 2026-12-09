"""Job payload screen: identifiers are not contact data (CI flake on 0129196, run 48327568914)."""

import pytest

from app.jobs import registry

SPEC = registry.REGISTRY[("account.audit_snapshot", 1)]


@pytest.mark.parametrize(
    "account_id",
    [
        "f9281f06-5657-43af-9ee3-03320216863b",  # the id that failed CI: last group reads as 0332 0216863
        "00000000-0000-4000-8000-923001234567",  # +92 3xx shape inside a UUID
        "F9281F06-5657-43AF-9EE3-03320216863B",  # upper-case canonical form
    ],
)
def test_uuid_whose_digits_look_like_a_phone_is_accepted(account_id: str) -> None:
    assert registry.validate_payload(SPEC, {"account_id": account_id}) == {"account_id": account_id.lower()}


@pytest.mark.parametrize(
    "note", ["call 03001234567", "x-03320216863b", "03320216863b", "{f9281f06-5657-43af-9ee3-03320216863b}"]
)
def test_phone_shapes_that_are_not_canonical_uuids_are_still_refused(note: str) -> None:
    spec = registry.REGISTRY[("diagnostic.noop", 1)]
    with pytest.raises(registry.PayloadRejected, match="contact data"):
        registry.validate_payload(spec, {"note": note})
