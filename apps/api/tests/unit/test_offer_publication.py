"""Offer publication rules without a database (audit F028, F029, F030)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.offers import schemas

NOW = datetime(2026, 10, 23, 7, 0, tzinfo=UTC)
AUDIENCE = "Independent schools in Lahore"
EVIDENCE = {
    "ref": "internal-demo:fees-2026-10",
    "type": "internal-demo",
    "recorded_at": "2026-10-20T10:00:00Z",
    "description": "Fee tracking demoed against a reviewed build",
}


def claim(code: str = "fee_tracking", **extra: Any) -> dict[str, Any]:
    return {
        "capability_code": code,
        "summary": "Tracks school fee payments",
        "readiness": "available",
        "approved_for_sales": True,
        "evidence_refs": [EVIDENCE["ref"]],
        "approval_note": "Demoed against reviewed build",
    } | extra


def content(**overrides: Any) -> schemas.RevisionContent:
    body: dict[str, Any] = {
        "capability_version": "build-2026-10-20",
        "capability_matrix": [claim()],
        "exclusions": ["Payroll is not included"],
        "dependencies": ["School provides a fee schedule spreadsheet"],
        "evidence_references": [EVIDENCE],
    }
    return schemas.RevisionContent.model_validate(body | overrides)


def refusal(revision: schemas.RevisionContent, audience: str = AUDIENCE, now: datetime = NOW) -> str:
    with pytest.raises(schemas.PublicationRefused) as caught:
        schemas.assert_publishable(revision, audience=audience, now=now)
    return str(caught.value)


def test_baseline_content_is_publishable() -> None:
    schemas.assert_publishable(content(), audience=AUDIENCE, now=NOW)


@pytest.mark.parametrize(
    "dependency",
    ["Integrates with QuickBooks and Odoo", "Go-live guaranteed within 2 weeks", "99.9% uptime SLA included"],
)
def test_commitments_in_dependencies_are_refused(dependency: str) -> None:
    message = refusal(content(dependencies=["School provides a fee schedule spreadsheet", dependency]))
    assert message == "dependency 2 contains a delivery, SLA, guarantee or integration commitment"
    assert dependency not in message  # free text is never echoed


@pytest.mark.parametrize(
    "exclusion",
    ["99.9% uptime SLA included", "Integrates with QuickBooks", "Delivered in 10 days", "Guaranteed go-live"],
)
def test_exclusions_that_state_a_commitment_are_refused(exclusion: str) -> None:
    message = refusal(content(exclusions=[exclusion]))
    assert message == ("exclusion 1 states a delivery, SLA, guarantee or integration commitment without denying it")


@pytest.mark.parametrize(
    "exclusion",
    [
        "No uptime SLA is offered",
        "Go-live dates are not guaranteed",
        "Integration with QuickBooks is excluded",
        "We don't guarantee delivery within 2 weeks",
        "Payroll is not included",
    ],
)
def test_exclusions_that_deny_a_commitment_are_allowed(exclusion: str) -> None:
    schemas.assert_publishable(content(exclusions=[exclusion]), audience=AUDIENCE, now=NOW)


@pytest.mark.parametrize("audience", ["Schools needing go-live within 2 weeks", "Schools wanting a 99.9% uptime SLA"])
def test_commitment_in_the_audience_is_refused(audience: str) -> None:
    assert refusal(content(), audience=audience) == (
        "offer audience contains a delivery, SLA, guarantee or integration commitment"
    )


def test_future_dated_evidence_is_refused_and_present_evidence_is_not() -> None:
    future = {**EVIDENCE, "recorded_at": "2099-01-01T00:00:00Z"}
    assert refusal(content(evidence_references=[future])) == (
        "evidence internal-demo:fees-2026-10 is dated in the future"
    )
    at_now = {**EVIDENCE, "recorded_at": NOW.isoformat()}
    schemas.assert_publishable(content(evidence_references=[at_now]), audience=AUDIENCE, now=NOW)
    just_after = {**EVIDENCE, "recorded_at": (NOW + timedelta(seconds=1)).isoformat()}
    assert "dated in the future" in refusal(content(evidence_references=[just_after]))


def test_future_dated_price_evidence_is_refused() -> None:
    price_evidence = {
        **EVIDENCE,
        "ref": "owner-review:price-2026-11",
        "type": "owner-review",
        "recorded_at": "2026-11-30T00:00:00Z",
    }
    rule = {
        "code": "per_student",
        "description": "Monthly fee per enrolled student",
        "currency": "PKR",
        "amount": "150.00",
        "unit": "per_student_month",
        "approved": True,
        "evidence_ref": price_evidence["ref"],
    }
    revision = content(price_rules=[rule], evidence_references=[EVIDENCE, price_evidence])
    assert refusal(revision) == "evidence owner-review:price-2026-11 is dated in the future"


def test_sellable_proposals_keep_only_claims_that_pass_on_their_own() -> None:
    revision = content(
        capability_matrix=[
            claim(),
            claim("parent_portal", readiness="planned"),
            claim("admissions_intake", evidence_refs=[]),
            claim("reporting", approval_note=None),
            claim("timetable", readiness="limited"),
            claim("transport", summary="Integrates with Odoo"),
            claim("library", approved_for_sales=False),
        ]
    )
    assert [c.capability_code for c in schemas.sellable_proposals(revision)] == ["fee_tracking"]
    assert len(revision.approved_claims()) == 6  # proposals are kept in the matrix; publication refuses them
