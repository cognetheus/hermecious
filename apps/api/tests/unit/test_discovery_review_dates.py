"""Wall-clock early warning for the operator CSV seed rights review (audit T1, F057, F074).

`operator_seed_csv` is reviewed in code (`seed_import.DESCRIPTOR.last_reviewed_at`), not in settings, and
`registry.check_descriptor` refuses it once the review is older than `review_valid_days`. Every integration test runs
on a frozen 2026 clock, so without this test CI would stay green while every real CSV import, seed review run and
admission of a staged seed row started failing with `rights_review_expired`. This test reads the real clock on purpose:
it starts failing 30 days before the lapse so the owner has time to re-review. Never "fix" it by moving the date
without that review (docs/runbooks/discovery-sources.md, "CSV seed policy review").
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.discovery import registry, seed_import

WARNING_DAYS = 30


def _lapses_at() -> datetime:
    reviewed = seed_import.DESCRIPTOR.last_reviewed_at
    assert reviewed is not None
    return reviewed + timedelta(days=seed_import.DESCRIPTOR.review_valid_days)


def test_the_lapse_instant_is_where_the_policy_check_says_it_is() -> None:
    lapses = _lapses_at()
    assert lapses == datetime(2027, 10, 23, tzinfo=UTC)  # the date recorded in the runbook
    registry.check_descriptor(seed_import.DESCRIPTOR, "production", now=lapses)
    with pytest.raises(registry.SourcePolicyError, match="rights_review_expired"):
        registry.check_descriptor(seed_import.DESCRIPTOR, "production", now=lapses + timedelta(seconds=1))


def test_the_operator_csv_rights_review_is_renewed_well_before_it_lapses() -> None:
    lapses = _lapses_at()
    assert datetime.now(UTC) < lapses - timedelta(days=WARNING_DAYS), (
        f"The operator_seed_csv rights review lapses at {lapses.isoformat()}. After that, CSV imports, seed review "
        "runs and admission of staged seed rows are refused (rights_review_expired). The owner must re-review the CSV "
        "seed policy and record the new review (last_reviewed_at, reviewed_by) in app/discovery/seed_import.py and "
        "in docs/runbooks/discovery-sources.md before then."
    )
