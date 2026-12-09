"""School operations brief generation and reads (P3.2, ADR-017).

Inputs are the account's **current** P1.4 facts (any verification status;
the rubric decides what may count) plus the number of reviewed P2.3 links.
Each fact carries its source's current rights (a withdrawn or narrowed
descriptor makes it `revoked`) and whether its listing link is under P2.3
reallocation review (`held`). Generation is serialised per account and
compares only with the newest snapshot: identical evidence replays that
snapshot, anything else appends a new one. Reads compare the newest snapshot
with today's digest and flag `needs_reassessment` when facts were added,
corrected or rejected, or their source rights expired or were withdrawn.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import and_, exists, func, select
from sqlalchemy.orm import Session, aliased

from app.accounts import management
from app.accounts import service as account_service
from app.accounts.models import Account, AccountFact, AccountStatus, SourceRecord
from app.auth.dependencies import Capability
from app.auth.service import Actor
from app.core.clock import Clock
from app.core.errors import Conflict, NotFound
from app.discovery import osm, registry
from app.discovery.models import DiscoveryCandidate
from app.research import service as research_service
from app.resolution.models import CandidateAccountLink, IdentitySuggestion
from app.signals import rubric
from app.signals.models import SchoolSignalSnapshot


def _source_join(org: uuid.UUID) -> Any:
    return (SourceRecord.organization_id == org) & (SourceRecord.id == AccountFact.source_record_id)


def _account(db: Session, org: uuid.UUID, account_id: uuid.UUID) -> Account:
    account = db.scalar(select(Account).where(Account.organization_id == org, Account.id == account_id))
    if account is None:
        raise NotFound()
    return account


def _earliest(*moments: datetime | None) -> datetime | None:
    """A fact is usable only while both the fact itself and its source are within their validity."""
    present = [m for m in moments if m is not None]
    return min(present) if present else None


def attribution(provider: str) -> str | None:
    """Credit text a provider's licence requires next to its data (e.g. OpenStreetMap's ODbL notice)."""
    if provider == osm.PROVIDER:
        return osm.ATTRIBUTION
    descriptor = registry.DESCRIPTORS.get(provider)
    return descriptor.attribution if descriptor else None


def evidence_fact(
    fact: AccountFact, source: SourceRecord | None, now: datetime, environment: str, held: bool = False
) -> rubric.EvidenceFact:
    """One fact as the rubric sees it, with its source's rights judged now (shared by briefs and evaluation)."""
    return rubric.EvidenceFact(
        fact_id=str(fact.id), claim_type=fact.claim_type, value=fact.typed_value_json,
        verification_status=fact.verification_status, observed_at=fact.observed_at,
        source_id=str(source.id) if source else None, source_url=source.source_url if source else None,
        storage_class=source.permitted_storage_class if source else None,
        source_expires_at=_earliest(fact.expires_at, source.expires_at if source else None),
        attribution=attribution(source.provider) if source else None,
        rights_refusal=research_service.rights_refusal(source, environment, now) if source else None, held=held,
    )  # fmt: skip


def _held_sources(db: Session, org: uuid.UUID, account_id: uuid.UUID) -> list[tuple[uuid.UUID, datetime]]:
    """(source, linked_at) of listings still linked to this account whose link is in P2.3 reallocation review."""
    rows = db.execute(
        select(DiscoveryCandidate.source_record_id, CandidateAccountLink.linked_at)
        .join(CandidateAccountLink, and_(CandidateAccountLink.organization_id == org,
                                         CandidateAccountLink.candidate_id == DiscoveryCandidate.id))
        .join(IdentitySuggestion, and_(IdentitySuggestion.organization_id == org,
                                       IdentitySuggestion.id == CandidateAccountLink.suggestion_id))
        .where(DiscoveryCandidate.organization_id == org, CandidateAccountLink.account_id == account_id,
               CandidateAccountLink.unlinked_at.is_(None), IdentitySuggestion.status == "reallocation_review",
               DiscoveryCandidate.source_record_id.is_not(None))
    ).all()  # fmt: skip
    return [(source_id, linked_at) for source_id, linked_at in rows if source_id is not None]


def evidence(
    db: Session, org: uuid.UUID, account_id: uuid.UUID, now: datetime
) -> tuple[list[rubric.EvidenceFact], int]:
    successor = aliased(AccountFact)
    rows = db.execute(
        select(AccountFact, SourceRecord)
        .outerjoin(SourceRecord, _source_join(org))
        .where(
            AccountFact.organization_id == org, AccountFact.account_id == account_id,
            ~exists().where(successor.organization_id == org, successor.supersedes_fact_id == AccountFact.id),
        )
    ).all()  # fmt: skip
    environment = research_service.deployment_environment()
    held = _held_sources(db, org, account_id)  # the facts P2.3 holds on undo: from that source, after linking
    facts = [
        evidence_fact(fact, source, now, environment, held=any(
            fact.source_record_id == source_id and fact.created_at >= linked_at for source_id, linked_at in held))
        for fact, source in rows
    ]  # fmt: skip
    links = int(
        db.scalar(
            select(func.count()).select_from(CandidateAccountLink).where(
                CandidateAccountLink.organization_id == org, CandidateAccountLink.account_id == account_id,
                CandidateAccountLink.unlinked_at.is_(None),
            )
        )
        or 0
    )  # fmt: skip
    return facts, links


def generate(db: Session, *, actor: Actor, clock: Clock, account_id: uuid.UUID) -> tuple[SchoolSignalSnapshot, bool]:
    account_service._require(actor, Capability.MUTATE)
    org = actor.organization_id
    account = _account(db, org, account_id)
    if account.status == AccountStatus.EXCLUDED:
        raise Conflict("archived accounts are not assessed")
    # Serialise generation per account, then compare with the *newest* brief only: evidence that changes and then
    # changes back (A -> B -> A) must produce a new current brief, not resurrect an older one behind B.
    db.scalar(select(Account.id).where(Account.organization_id == org, Account.id == account_id).with_for_update())
    now = clock.now()  # read under the lock, so a later brief never carries an earlier time than the one before it
    facts, links = evidence(db, org, account_id, now)
    digest, inputs = rubric.input_digest(facts, now, links)
    head = newest(db, org, account_id, digest)
    if head is not None and (head.rubric_version, head.input_digest) == (rubric.RUBRIC_VERSION, digest):
        db.commit()
        return head, False
    brief = rubric.evaluate(facts, now, links)
    snapshot = SchoolSignalSnapshot(
        organization_id=org, account_id=account_id, rubric_version=rubric.RUBRIC_VERSION, input_digest=digest,
        inputs_json=inputs, signals_json=brief, linked_listings=links, created_by=actor.user_id, created_at=now,
    )  # fmt: skip
    db.add(snapshot)
    db.flush()
    management._audit(db, actor, clock, "account.school_signals_generated", account_id,
                      {"snapshot_id": str(snapshot.id), "rubric_version": rubric.RUBRIC_VERSION,
                       "states": {k: v["state"] for k, v in brief["signals"].items()}})  # fmt: skip
    db.commit()
    return snapshot, True


def newest(
    db: Session, org: uuid.UUID, account_id: uuid.UUID, digest: str | None = None
) -> SchoolSignalSnapshot | None:
    """The current brief: the latest by time; among equal times, the one matching `digest` (deterministic)."""
    latest_at = db.scalar(
        select(func.max(SchoolSignalSnapshot.created_at)).where(
            SchoolSignalSnapshot.organization_id == org, SchoolSignalSnapshot.account_id == account_id
        )
    )
    if latest_at is None:
        return None
    tied = list(
        db.scalars(
            select(SchoolSignalSnapshot)
            .where(
                SchoolSignalSnapshot.organization_id == org,
                SchoolSignalSnapshot.account_id == account_id,
                SchoolSignalSnapshot.created_at == latest_at,
            )
            .order_by(SchoolSignalSnapshot.id)
        )
    )
    match = next((t for t in tied if (t.rubric_version, t.input_digest) == (rubric.RUBRIC_VERSION, digest)), None)
    return match or tied[-1]


def _citations(db: Session, org: uuid.UUID, snapshot: SchoolSignalSnapshot, now: datetime) -> dict[str, Any]:
    ids = {uuid.UUID(i["fact_id"]) for i in snapshot.inputs_json}
    if not ids:
        return {}
    successor = aliased(AccountFact)
    rows = db.execute(
        select(AccountFact, SourceRecord, exists().where(successor.organization_id == org,
                                                         successor.supersedes_fact_id == AccountFact.id))
        .outerjoin(SourceRecord, _source_join(org))
        .where(AccountFact.organization_id == org, AccountFact.id.in_(ids))
    ).all()  # fmt: skip
    out: dict[str, Any] = {}
    for fact, source, superseded in rows:
        lapses_at = _earliest(fact.expires_at, source.expires_at if source else None)  # as the rubric judges it
        expired = bool(source and lapses_at and lapses_at <= now)
        out[str(fact.id)] = {
            "claim_type": fact.claim_type, "verification_status": fact.verification_status,
            "observed_at": fact.observed_at.isoformat(), "superseded": bool(superseded),
            "has_excerpt": fact.evidence_excerpt is not None,
            "source": None if source is None else {
                "provider": source.provider, "source_url": source.source_url,
                "storage_class": source.permitted_storage_class, "rights_policy_version": source.rights_policy_version,
                "expires_at": source.expires_at.isoformat() if source.expires_at else None, "expired": expired,
                "attribution": attribution(source.provider),
            },
        }  # fmt: skip
    return out


def snapshot_view(db: Session, snapshot: SchoolSignalSnapshot, now: datetime) -> dict[str, Any]:
    signals = snapshot.signals_json["signals"]
    return {
        "id": str(snapshot.id), "account_id": str(snapshot.account_id), "rubric_version": snapshot.rubric_version,
        "input_digest": snapshot.input_digest, "inputs": snapshot.inputs_json,
        "linked_listings": snapshot.linked_listings,
        # JSONB does not keep key order: always present the six keys in the rubric's canonical order.
        "signals": {k: signals[k] for k in rubric.KEYS if k in signals},
        "created_at": snapshot.created_at.isoformat(),
        "created_by": str(snapshot.created_by), "citations": _citations(db, snapshot.organization_id, snapshot, now),
        "ranking": None,  # deliberately absent: this brief never prioritises or qualifies a school
    }  # fmt: skip


def latest(db: Session, org: uuid.UUID, account_id: uuid.UUID, now: datetime) -> dict[str, Any]:
    _account(db, org, account_id)
    history = list(
        db.scalars(
            select(SchoolSignalSnapshot)
            .where(SchoolSignalSnapshot.organization_id == org, SchoolSignalSnapshot.account_id == account_id)
            .order_by(SchoolSignalSnapshot.created_at.desc(), SchoolSignalSnapshot.id.desc())
            .limit(20)
        )
    )
    facts, links = evidence(db, org, account_id, now)
    current_digest, _ = rubric.input_digest(facts, now, links)
    head = newest(db, org, account_id, current_digest)
    return {
        "latest": snapshot_view(db, head, now) if head else None,
        "needs_reassessment": (
            head is None or head.input_digest != current_digest or head.rubric_version != rubric.RUBRIC_VERSION
        ),
        "current_input_digest": current_digest,
        "history": [{"id": str(s.id), "created_at": s.created_at.isoformat(), "input_digest": s.input_digest,
                     "rubric_version": s.rubric_version} for s in history],
    }  # fmt: skip


def get_snapshot(db: Session, org: uuid.UUID, snapshot_id: uuid.UUID) -> SchoolSignalSnapshot:
    snapshot = db.scalar(
        select(SchoolSignalSnapshot).where(
            SchoolSignalSnapshot.organization_id == org, SchoolSignalSnapshot.id == snapshot_id
        )
    )
    if snapshot is None:
        raise NotFound()
    return snapshot
