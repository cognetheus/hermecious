"""P3.1/P3.2/P3.4 source-rights re-checks (pure): a descriptor that is withdrawn or narrowed after capture."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from app.accounts.models import SourceRecord
from app.discovery import registry
from app.discovery.contracts import Operation
from app.research import service

NOW = datetime(2026, 10, 25, 7, 0, tzinfo=UTC)
FIXTURE = registry.DESCRIPTORS[registry.FIXTURE_PROVIDER]


def source(storage: str = "full_allowed", provider: str = registry.FIXTURE_PROVIDER, **extra: object) -> SourceRecord:
    fields: dict[str, object] = {
        "provider": provider, "permitted_storage_class": storage, "external_key": f"{provider}:cvg-johar-town",
        "source_url": "https://school.fixture.example/record/1", "expires_at": NOW + timedelta(days=30),
        "rights_policy_version": registry.FIXTURE_RIGHTS_POLICY,
    }  # fmt: skip
    return SourceRecord(**(fields | extra))


@pytest.fixture
def descriptor(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    def install(**changes: object) -> None:
        monkeypatch.setitem(registry.DESCRIPTORS, registry.FIXTURE_PROVIDER, FIXTURE.model_copy(update=changes))

    return install


def test_current_rights_allow_research_and_use() -> None:
    assert service.ineligibility(source(), "test", NOW) is None
    assert service.rights_refusal(source(), "test", NOW) is None


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"max_storage_class": "derived_only"}, "storage_class_not_licensed"),
        ({"permitted_operations": frozenset(Operation) - {Operation.STORE_FULL}}, "operation_not_licensed:store_full"),
        ({"enabled": False}, "provider_disabled"),
        ({"environments": frozenset({"development"})}, "provider_not_enabled_in_environment"),
        ({"rights_policy_version": "fixture-synthetic-2026-12"}, "rights_version_mismatch"),
    ],
)
def test_a_withdrawn_or_narrowed_descriptor_refuses_research_and_use(
    descriptor: Callable[..., None], changes: dict[str, object], reason: str
) -> None:
    descriptor(**changes)
    assert service.ineligibility(source(), "test", NOW) == reason
    assert service.rights_refusal(source(), "test", NOW) == reason


def test_a_narrowed_descriptor_still_permits_a_source_within_it(descriptor: Callable[..., None]) -> None:
    descriptor(max_storage_class="derived_only", permitted_operations=frozenset(Operation) - {Operation.STORE_FULL})
    assert service.ineligibility(source("derived_only"), "test", NOW) is None
    assert service.rights_refusal(source("derived_only"), "test", NOW) is None


def test_use_rights_follow_the_provider_allowlist_without_a_descriptor() -> None:
    manual = source(provider="first_party_website", external_key=None, rights_policy_version="rights-2026-10-23")
    assert service.rights_refusal(manual, "test", NOW) is None
    unlisted = source(provider="google_places", storage="derived_only")  # Places may keep only the place id
    assert service.rights_refusal(unlisted, "test", NOW) == "source_rights_not_permitted"


def test_an_unknown_environment_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERMECIOUS_ENV", raising=False)
    assert service.deployment_environment() == ""
    assert service.rights_refusal(source(), service.deployment_environment(), NOW) == (
        "provider_not_enabled_in_environment"
    )
