"""The synthetic discovery fixture keeps its authored age on a wall clock (CI and E2E time bomb, found 2026-12-08).

The dataset's listings were authored as observed on 2026-10-20 with a 30-day retention window, so a worker running on
real time after 2026-11-19 staged every listing already expired and admission refused it. The worker now passes its
clock as `as_of`; frozen test clocks on DATASET_AS_OF's day keep the authored values byte for byte.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.discovery.contracts import SourceObservation
from app.discovery.fixture import DATASET_AS_OF, FixtureFaults, FixtureLahoreSchoolsAdapter
from app.discovery.registry import DESCRIPTORS, FIXTURE_PROVIDER

TTL = DESCRIPTORS[FIXTURE_PROVIDER].retention_ttl


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _times(adapter: FixtureLahoreSchoolsAdapter) -> dict[str, tuple[object, object]]:
    return {str(r["key"]): (r.get("observed_at"), r.get("expires_at")) for r in adapter._records()}


@pytest.mark.parametrize(
    "as_of", [None, DATASET_AS_OF, DATASET_AS_OF + timedelta(hours=23), DATASET_AS_OF - timedelta(days=90)]
)
def test_frozen_clocks_on_the_authored_day_or_earlier_see_the_authored_values(as_of: datetime | None) -> None:
    assert _times(FixtureLahoreSchoolsAdapter(as_of=as_of)) == _times(FixtureLahoreSchoolsAdapter())


@pytest.mark.parametrize("days", [1, 27, 46, 400])
def test_a_wall_clock_run_sees_the_fixture_at_its_authored_age(days: int) -> None:
    as_of = DATASET_AS_OF + timedelta(days=days, hours=5)
    authored = _times(FixtureLahoreSchoolsAdapter())
    rebased = _times(FixtureLahoreSchoolsAdapter(as_of=as_of))
    assert rebased.keys() == authored.keys()
    for key, (observed, expires) in authored.items():
        assert isinstance(observed, str)
        assert _parse(str(rebased[key][0])) - _parse(observed) == timedelta(days=days)
        if expires is None:
            assert rebased[key][1] is None
        else:
            assert isinstance(expires, str)
            assert _parse(str(rebased[key][1])) - _parse(expires) == timedelta(days=days)
            assert str(rebased[key][1]).endswith("Z")
        # Same retention verdict as on the authored day: fresh listings are still admissible, the expired one is not.
        retained_until = _parse(str(rebased[key][0])) + TTL
        assert (retained_until > as_of) == (_parse(observed) + TTL > DATASET_AS_OF)
    assert _parse(str(rebased["anarkali-academy"][1])) < as_of  # deliberately expired record stays expired
    assert _parse(str(rebased["gulberg-science"][1])) > as_of


def test_fetch_returns_the_rebased_observation_and_it_still_validates() -> None:
    as_of = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    raw = FixtureLahoreSchoolsAdapter(as_of=as_of).fetch(source_key="gulberg-science")
    observation = SourceObservation.model_validate(raw)
    assert observation.observed_at == datetime(2026, 12, 5, 6, 0, tzinfo=UTC)  # 3 days old, as authored
    assert observation.observed_at + TTL > as_of


def test_malformed_and_naive_timestamps_are_moved_without_becoming_valid() -> None:
    adapter = FixtureLahoreSchoolsAdapter(
        faults=FixtureFaults(malformed=True), as_of=DATASET_AS_OF + timedelta(days=10)
    )
    naive = next(r for r in adapter._records() if r.get("key") == "naive-time")
    assert naive["observed_at"] == "2026-10-30T06:00:00"  # still naive, so AwareDatetime still refuses it
