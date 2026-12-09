"""Whether a staged listing may still be persistently associated with an account (P2.3 links, P2.4 admission).

Shared by P2.4 admission (`runs.review_candidate`) and P2.3 confirmation of a candidate-to-account match
(`resolution.service.decide`): a source that cannot legally be kept associated never gets a lasting link.
Returns a stable reason code, or None when the evidence is still permitted at `now`.
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounts import policy
from app.accounts.models import SourceRecord
from app.core.settings import Settings
from app.discovery import osm, registry, seed_import
from app.discovery.models import DiscoveryCandidate


def association_refusal(
    db: Session, candidate: DiscoveryCandidate, now: datetime, environment: str, settings: Settings
) -> str | None:
    if candidate.expires_at is not None and candidate.expires_at <= now:
        return "candidate_rights_expired"
    if candidate.source_record_id is not None:
        source = db.scalar(
            select(SourceRecord).where(
                SourceRecord.organization_id == candidate.organization_id, SourceRecord.id == candidate.source_record_id
            )
        )
        if source is None or (source.expires_at is not None and source.expires_at <= now):
            return "source_rights_expired"
        try:
            policy.check_storage(source.provider, source.permitted_storage_class, None, source.external_key)
        except policy.RightsViolation:
            return "source_rights_not_permitted"
    if candidate.provider == registry.FIXTURE_PROVIDER:
        try:
            registry.check_descriptor(registry.DESCRIPTORS[registry.FIXTURE_PROVIDER], environment, now=now)
        except registry.SourcePolicyError as exc:
            return exc.reason
    if candidate.provider == seed_import.PROVIDER:
        try:
            registry.check_descriptor(seed_import.DESCRIPTOR, environment, now=now)
        except registry.SourcePolicyError as exc:
            return exc.reason
    if candidate.provider == osm.PROVIDER:  # the owner may have disabled OSM or its rights review may have lapsed
        try:
            registry.check_descriptor(osm.descriptor_from_settings(settings), environment, now=now)
        except registry.SourcePolicyError as exc:
            return exc.reason
    return None
