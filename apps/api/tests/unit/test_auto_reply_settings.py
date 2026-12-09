"""P6.5 (AUTO-02, ADR-035): simulated auto-replies are off by default and can never run where real inbound exists."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from app.autoreply.transport import AutoReplyTransportForbidden, SimulationTransport
from app.core.settings import Settings
from tests.factories import make_settings
from tests.unit.test_release_gate import PRODUCTION

SIGNED = {"intent_gate_signed_by": "Owner", "intent_gate_signed_at": datetime.now(UTC) - timedelta(days=1)}
PROVIDER_TEST = {
    "environment": "development", "whatsapp_mode": "provider_test", "whatsapp_waba_id": "100000000000001",
    "whatsapp_phone_number_id": "200000000000002", "whatsapp_access_token": "t" * 40,
    "whatsapp_test_identity_confirmed_by": "Owner", "whatsapp_test_identity_confirmed_at": datetime.now(UTC),
}  # fmt: skip


def test_off_by_default_and_simulation_needs_synthetic_reply_proposals() -> None:
    assert make_settings().auto_replies == "off"
    assert Settings.model_fields["auto_replies"].default == "off"
    on = make_settings(auto_replies="simulation", reply_proposals="fixtures")
    assert on.auto_replies == "simulation"


@pytest.mark.parametrize(
    "over",
    [
        {**PRODUCTION, "reply_proposals": "off"},  # production, whatever else is set
        {**PROVIDER_TEST, "reply_proposals": "fixtures"},  # real Meta test inbound is still real inbound
        {"reply_proposals": "off"},
        {"reply_proposals": "inbound", **SIGNED},  # even with a signed intent gate there is no real-inbound mode
    ],
    ids=["production", "provider_test", "reply_proposals_off", "reply_proposals_inbound"],
)
def test_defaults_and_refusals(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as refused:
        make_settings(auto_replies="simulation", **over)
    messages = [str(e.get("ctx", {}).get("error", "")) for e in refused.value.errors()]
    assert messages == ["HERMECIOUS_AUTO_REPLIES"]  # the setting's name only, never a value


def test_the_baseline_cases_are_valid_without_the_flag() -> None:
    """The refusals above come from the new flag, not from the other settings."""
    make_settings(**PROVIDER_TEST, reply_proposals="fixtures")
    make_settings(reply_proposals="inbound", **SIGNED)


def test_simulation_transport_refuses_production_and_meta_modes() -> None:
    assert SimulationTransport(make_settings()).submit.__name__ == "submit"
    for settings in (make_settings(**PRODUCTION), make_settings(**PROVIDER_TEST)):
        with pytest.raises(AutoReplyTransportForbidden):
            SimulationTransport(settings)
    copy = make_settings().model_copy(update={"environment": "production"})  # a copy that skipped validation
    with pytest.raises(AutoReplyTransportForbidden):
        SimulationTransport(copy)
