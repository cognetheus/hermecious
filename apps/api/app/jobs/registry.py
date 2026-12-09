"""Allowlisted job types: (job_type, schema_version) -> payload model + handler (P1.5).

Nothing else can run. There is no way to enqueue a class name, function path,
shell command or unknown version; payloads are typed, bounded and must not
carry credentials or contact data.
"""

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.accounts.models import Account, AccountAuditSnapshot, AccountFact
from app.core.logging import scrub_text

MAX_PAYLOAD_BYTES = 16 * 1024
_SECRET_KEYS = {"password", "passwd", "secret", "token", "api_key", "apikey", "authorization", "cookie", "session"}


class JobError(Exception):
    """Base for classified handler failures. `error_class` is a safe, fixed taxonomy label."""

    error_class = "job_error"

    def __init__(self, error_class: str | None = None) -> None:
        super().__init__(error_class or self.error_class)
        if error_class:
            self.error_class = error_class


class TransientJobError(JobError):
    error_class = "transient_error"


class PermanentJobError(JobError):
    error_class = "permanent_error"


class LeaseLostError(TransientJobError):
    """Another worker owns this job now (our lease expired): stop; the fenced completion is refused anyway."""

    error_class = "lease_lost"


class PayloadRejected(ValueError):
    """Enqueue refused: unknown type/version, invalid, oversized or sensitive payload. Message is safe."""


@dataclass(frozen=True)
class JobContext:
    job_id: uuid.UUID
    organization_id: uuid.UUID
    attempt: int
    now: datetime
    environment: str | None = None  # P2.4: handlers that select providers re-check policy for this environment
    max_attempts: int = 1
    renew_lease: Callable[[], bool] | None = None  # fenced heartbeat; None outside the runner (direct calls)


def keep_alive(ctx: JobContext) -> None:
    """Extend this attempt's lease before more long-running work (pages, sources, items).

    Leases are short (60 s) so a dead worker's job is rescued quickly; a live worker renews between steps instead
    of racing its own lease. If the lease was already taken over, stop: our completion would be refused anyway.
    """
    if ctx.renew_lease is not None and not ctx.renew_lease():
        raise LeaseLostError()


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NoopPayload(_Payload):
    note: str | None = Field(default=None, max_length=100)


class AccountSnapshotPayload(_Payload):
    account_id: uuid.UUID


Handler = Callable[[Session, JobContext, Any], dict[str, Any]]


@dataclass(frozen=True)
class JobSpec:
    job_type: str
    version: int
    payload_model: type[_Payload]
    handler: Handler
    max_attempts: int
    environments: frozenset[str]


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _noop(db: Session, ctx: JobContext, payload: NoopPayload) -> dict[str, Any]:
    return {"noop": True}


def _account_snapshot(db: Session, ctx: JobContext, payload: AccountSnapshotPayload) -> dict[str, Any]:
    """DB-only effect: one sanitized count snapshot per job (UNIQUE(organization_id, job_id))."""
    account = db.scalar(
        select(Account).where(Account.id == payload.account_id, Account.organization_id == ctx.organization_id)
    )
    if account is None:
        raise PermanentJobError("account_not_found")
    scoped = (AccountFact.organization_id == ctx.organization_id) & (AccountFact.account_id == account.id)
    total = db.scalar(select(func.count()).select_from(AccountFact).where(scoped)) or 0
    superseded = (
        db.scalar(
            select(func.count())
            .select_from(AccountFact)
            .where(scoped, AccountFact.id.in_(select(AccountFact.supersedes_fact_id).where(scoped)))
        )
        or 0
    )
    summary = {"account_version": account.version, "fact_count": total, "current_fact_count": total - superseded}
    db.execute(
        insert(AccountAuditSnapshot)
        .values(
            organization_id=ctx.organization_id,
            account_id=account.id,
            job_id=ctx.job_id,
            snapshot_digest=digest(summary),
            taken_at=ctx.now,
            **summary,
        )
        .on_conflict_do_nothing(index_elements=["organization_id", "job_id"])
    )
    return summary


def _discovery_run(db: Session, ctx: JobContext, payload: Any) -> dict[str, Any]:
    from app.discovery.runs import handle_run_job  # noqa: PLC0415  # avoids an import cycle with app.discovery

    result: dict[str, Any] = handle_run_job(db, ctx, payload)
    return result


class DiscoveryRunPayload(_Payload):
    """`discovery.run` v1 (P2.4): the run row holds the budget and policy snapshot; the payload only names it."""

    run_id: uuid.UUID


def _research_run(db: Session, ctx: JobContext, payload: Any) -> dict[str, Any]:
    from app.research.service import handle_research_job  # noqa: PLC0415  # avoids an import cycle

    result: dict[str, Any] = handle_research_job(db, ctx, payload)
    return result


class ResearchRunPayload(_Payload):
    """`research.run` v1 (P3.1): the run row holds the source selection and budget; the payload only names it."""

    run_id: uuid.UUID


def _simulation_run(db: Session, ctx: JobContext, payload: Any) -> dict[str, Any]:
    from app.core.settings import load_settings  # noqa: PLC0415
    from app.simulations.service import handle_simulation_job  # noqa: PLC0415  # avoids an import cycle

    result: dict[str, Any] = handle_simulation_job(db, ctx, payload, load_settings)
    return result


class SimulationRunPayload(_Payload):
    """`simulation.run` v1 (P4.5): a zero-egress dry run. Names the run only; it can never send anything."""

    run_id: uuid.UUID


def _provider_inbox(db: Session, ctx: JobContext, payload: Any) -> dict[str, Any]:
    from app.core.settings import load_settings  # noqa: PLC0415
    from app.whatsapp.inbox import handle  # noqa: PLC0415  # avoids an import cycle

    result: dict[str, Any] = handle(db, ctx, payload, load_settings())
    return result


class ProviderInboxPayload(_Payload):
    """`provider_inbox.process` v1 (P5.2): process signed inbound webhook items. Receives facts; never sends."""

    connection_id: uuid.UUID


def _inbox_rebuild(db: Session, ctx: JobContext, payload: Any) -> dict[str, Any]:
    from app.inbox.service import rebuild  # noqa: PLC0415  # avoids an import cycle

    result = rebuild(db, ctx.organization_id, payload.connection_id, ctx.now)
    db.commit()
    return result


class InboxRebuildPayload(_Payload):
    """`inbox.rebuild` v1 (P5.4): recompute inbox threads from the signed source tables. Reads only; never sends."""

    connection_id: uuid.UUID


def _intent_classify(db: Session, ctx: JobContext, payload: Any) -> dict[str, Any]:
    from app.core.settings import load_settings  # noqa: PLC0415
    from app.intent.service import backfill  # noqa: PLC0415  # avoids an import cycle
    from app.whatsapp.content import keyring  # noqa: PLC0415

    return backfill(db, ctx.organization_id, payload.connection_id, keyring(load_settings()), ctx.now, ctx)


def _auto_reply(db: Session, ctx: JobContext, payload: Any) -> dict[str, Any]:
    from app.autoreply.orchestrator import handle  # noqa: PLC0415  # avoids an import cycle

    return handle(db, ctx, payload)


class AutoReplyPayload(_Payload):
    """`conversation.auto_reply` v1 (P6.5, ADR-035): approve-or-skip one draft and pass it through the dispatch fence
    with the zero-egress simulation transport. Never retried; never in production."""

    proposal_id: uuid.UUID


class IntentClassifyPayload(_Payload):
    """`intent.classify` v1 (P6.1): classify signed inbound messages lacking an observation for the current
    classifier version. Labels for human review only; never sends, suppresses or grants."""

    connection_id: uuid.UUID


REGISTRY: dict[tuple[str, int], JobSpec] = {
    ("diagnostic.noop", 1): JobSpec(
        "diagnostic.noop", 1, NoopPayload, _noop, max_attempts=3, environments=frozenset({"development", "test"})
    ),
    ("account.audit_snapshot", 1): JobSpec(
        "account.audit_snapshot",
        1,
        AccountSnapshotPayload,
        _account_snapshot,
        max_attempts=5,
        environments=frozenset({"development", "test", "production"}),
    ),
    ("research.run", 1): JobSpec(
        "research.run",
        1,
        ResearchRunPayload,
        _research_run,
        max_attempts=3,
        environments=frozenset({"development", "test", "production"}),
    ),
    ("discovery.run", 1): JobSpec(
        "discovery.run",
        1,
        DiscoveryRunPayload,
        _discovery_run,
        max_attempts=3,
        environments=frozenset({"development", "test", "production"}),
    ),
    ("provider_inbox.process", 1): JobSpec(
        "provider_inbox.process",
        1,
        ProviderInboxPayload,
        _provider_inbox,
        max_attempts=5,
        environments=frozenset({"development", "test", "production"}),
    ),
    ("inbox.rebuild", 1): JobSpec(
        "inbox.rebuild",
        1,
        InboxRebuildPayload,
        _inbox_rebuild,
        max_attempts=3,
        environments=frozenset({"development", "test", "production"}),
    ),
    ("intent.classify", 1): JobSpec(
        "intent.classify",
        1,
        IntentClassifyPayload,
        _intent_classify,
        max_attempts=3,
        environments=frozenset({"development", "test", "production"}),
    ),
    ("simulation.run", 1): JobSpec(
        "simulation.run",
        1,
        SimulationRunPayload,
        _simulation_run,
        max_attempts=3,
        environments=frozenset({"development", "test", "production"}),
    ),
    ("conversation.auto_reply", 1): JobSpec(
        "conversation.auto_reply",
        1,
        AutoReplyPayload,
        _auto_reply,
        max_attempts=1,
        environments=frozenset({"development", "test"}),
    ),
}


def resolve(job_type: str, version: int, environment: str) -> JobSpec:
    spec = REGISTRY.get((job_type, version))
    if spec is None:
        raise PayloadRejected("job type or schema version is not registered")
    if environment not in spec.environments:
        raise PayloadRejected("job type is not enabled in this environment")
    return spec


def _is_canonical_uuid(value: str) -> bool:
    """A canonical UUID is an identifier, never contact data.

    Without this, the phone scrubber matches a UUID whose last group happens to be
    digits starting "03" (e.g. ``...-03320216863b``) and a valid account id is refused.
    """
    try:
        return str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _check_sensitive(value: Any, key: str | None = None) -> None:
    if key is not None and key.lower() in _SECRET_KEYS:
        raise PayloadRejected("payload must not contain credential fields")
    if isinstance(value, dict):
        for k, v in value.items():
            _check_sensitive(v, str(k))
    elif isinstance(value, list):
        for v in value:
            _check_sensitive(v)
    elif isinstance(value, str) and not _is_canonical_uuid(value) and scrub_text(value, MAX_PAYLOAD_BYTES) != value:
        # Anything the log scrubber would redact (credentials, emails, phones) is refused outright.
        raise PayloadRejected("payload must not contain credentials or contact data")


def validate_payload(spec: JobSpec, payload: Any) -> dict[str, Any]:
    """Typed, bounded, non-sensitive canonical payload, or PayloadRejected."""
    if not isinstance(payload, dict):
        raise PayloadRejected("payload must be an object")
    if len(canonical_json(payload).encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise PayloadRejected("payload is too large")
    _check_sensitive(payload)
    try:
        model = spec.payload_model.model_validate(payload)
    except ValidationError:
        raise PayloadRejected("payload does not match the job schema") from None
    return model.model_dump(mode="json")
