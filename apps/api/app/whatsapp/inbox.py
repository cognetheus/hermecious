"""Durable webhook inbox and idempotent processor (P5.2, ADR-027). Receives facts; never sends or replies.

**Receive** (inside the webhook request, after the signature check):
- one envelope row (a body digest and counts);
- one item row per *logical* fact, deduplicated per connection by `logical_key`;
- one outbox-coupled `provider_inbox.process` job per affected connection.

All of it commits before the 200, so a database failure becomes a 5xx and Meta retries.

**Process** (worker): one pending item per transaction, claimed with `SKIP LOCKED`. The domain change and the
processed marker commit together. Domain rows are unique on the provider message id, so a redelivery or two
racing workers produce one logical result.
- **Statuses:** every observation is kept; the projection is recomputed from all of them in provider-timestamp
  order, never regresses, and flags contradictions.
- **Inbound:** sender stored only as a keyed digest; a known contact gets a verified service-window time
  (never consent); an authenticated STOP suppresses the number (P4.3); an unknown sender stays unassigned.
"""

import hashlib
import logging
import uuid
from datetime import datetime
from typing import Any

import psycopg
import sqlalchemy.exc
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.accounts import management
from app.accounts import service as account_service
from app.auth.dependencies import Capability
from app.auth.models import Role
from app.auth.service import Actor
from app.contacts import addresses
from app.contacts import service as contacts
from app.contacts.addresses import Keyring
from app.contacts.models import Contact, SuppressionEntry
from app.core.clock import Clock, FixedClock
from app.core.errors import DependencyUnavailable, NotFound
from app.core.settings import Settings
from app.inbox import service as inbox
from app.intent import service as intent
from app.jobs import registry as job_registry
from app.jobs import service as job_service
from app.whatsapp import content, webhook
from app.whatsapp.models import (
    ProviderConnection,
    ProviderEventItem,
    ProviderInboundMessage,
    ProviderMessageStatus,
    ProviderServiceWindow,
    ProviderStatusObservation,
    ProviderWebhookEnvelope,
)

logger = logging.getLogger("app.whatsapp")
_DB_TRANSIENT = (psycopg.OperationalError, sqlalchemy.exc.OperationalError, sqlalchemy.exc.DisconnectionError)
JOB_TYPE, JOB_VERSION = "provider_inbox.process", 1
BATCH = 200
REQUEUE_LIMIT = 1000
_RANK = {"sent": 1, "delivered": 2, "read": 3}


# --- receive -------------------------------------------------------------------------------------------------


def _bound(db: Session, settings: Settings, items: list[webhook.Item]) -> dict[str, ProviderConnection]:
    """phone_number_id -> connection, only for the *configured* binding (WABA, phone and mode must all match)."""
    phones = {i.phone_number_id for i in items}
    if not phones:
        return {}
    rows = db.scalars(
        select(ProviderConnection).where(
            ProviderConnection.provider == "meta_whatsapp", ProviderConnection.phone_number_id.in_(phones)
        )
    )
    return {
        r.phone_number_id: r
        for r in rows
        if r.enabled and r.phone_number_id == settings.whatsapp_phone_number_id and r.mode == settings.whatsapp_mode
    }


class BatchTooLarge(Exception):
    """A signed body over the per-batch item limits; refused (413) rather than partially acknowledged."""


def receive(db: Session, *, settings: Settings, now: datetime, raw: bytes, request_id: str | None) -> dict[str, int]:
    """Persist a signature-verified body. Commits; raises on storage failure (the caller answers 5xx)."""
    parsed = webhook.parse(raw, now)
    if parsed.quarantine_reason == webhook.TOO_MANY_ITEMS:
        raise BatchTooLarge  # nothing stored, no 2xx: the sender must split the batch
    counts = dict(parsed.counts) | {"accepted": 0, "duplicates": 0, "unmapped": 0, "quarantined": 0}
    connections = _bound(db, settings, parsed.items)
    keys = contacts.keyring(settings) if any(i.sender_e164 for i in parsed.items) else None
    sealing = content.keyring(settings)
    envelope = ProviderWebhookEnvelope(
        provider="meta_whatsapp", body_sha256=hashlib.sha256(raw).hexdigest(), parse_status="accepted",
        quarantine_reason=parsed.quarantine_reason, counts_json={}, request_id=request_id, received_at=now,
    )  # fmt: skip
    db.add(envelope)
    db.flush()
    touched: set[uuid.UUID] = set()
    for item in parsed.items:
        connection = connections.get(item.phone_number_id)
        if connection is None or connection.waba_id != item.waba_id:
            counts["unmapped"] += 1  # never attached to any organization; nothing about it is stored
            continue
        normalized = dict(item.normalized)
        if item.sender_e164 is not None and keys is not None:
            key_id, key = keys.current
            normalized |= {
                "sender_key_id": key_id,
                "sender_digest": addresses.digest(key, item.sender_e164),
                "sender_hint": addresses.mask(item.sender_e164),
            }
            if len(keys.keys) > 1:  # digests only (never the number): an opt-out must reach rows under an older key
                normalized["sender_older_digests"] = {
                    k: addresses.digest(secret, item.sender_e164) for k, secret in keys.keys[1:]
                }
        if item.text_body and sealing is not None and item.provider_message_id and not item.quarantine:
            associated = content.aad(str(connection.id), item.provider_message_id)
            normalized["sealed_text"] = content.seal(sealing, associated, content.clean(item.text_body))
        state = "quarantined" if item.quarantine else "pending"
        inserted = db.scalar(
            insert(ProviderEventItem)
            .values(
                id=uuid.uuid4(), organization_id=connection.organization_id, provider_connection_id=connection.id,
                envelope_id=envelope.id, item_type=item.item_type,
                logical_key=item.logical_key(str(connection.id)), provider_message_id=item.provider_message_id,
                provider_timestamp=item.provider_timestamp, normalized_json=normalized, processing_status=state,
                error_class=item.quarantine, attempts=0, created_at=now,
            )
            .on_conflict_do_nothing(constraint="uq_provider_event_items_logical")
            .returning(ProviderEventItem.id)
        )  # fmt: skip
        if inserted is None:
            counts["duplicates"] += 1
        elif state == "quarantined":
            counts["quarantined"] += 1
            _quarantined_stop(db, connection, item, normalized, now)
        else:
            counts["accepted"] += 1
            touched.add(connection.id)
    for connection_id in sorted(touched, key=str):
        connection = next(c for c in connections.values() if c.id == connection_id)
        job_service.enqueue_job(
            db, organization_id=connection.organization_id, environment=settings.environment, job_type=JOB_TYPE,
            schema_version=JOB_VERSION, payload={"connection_id": str(connection_id)},
            idempotency_key=f"provider_inbox.{connection_id}.{envelope.id}", clock=FixedClock(now),
        )  # fmt: skip
    if not counts["accepted"] and not counts["duplicates"]:
        envelope.parse_status = "quarantined"
        envelope.quarantine_reason = parsed.quarantine_reason or (
            "webhook_unmapped" if counts["unmapped"] else "no_items"
        )
    envelope.counts_json = counts
    db.commit()  # durable before the HTTP 200
    logger.info("whatsapp.webhook_received", extra={"context": {"envelope_id": str(envelope.id), **counts}})
    return counts


# --- process -------------------------------------------------------------------------------------------------


def project(current: str | None, incoming: str) -> tuple[str, str | None]:
    """Next projected status and an optional conflict reason. Never regresses; contradictions are flagged."""
    if incoming == "unknown":
        return current or "unknown", None
    if current is None or current == "unknown":
        return incoming, None
    if incoming == "failed":
        if current in ("delivered", "read"):
            return current, "failed_after_delivered"  # keep the evidence, surface the contradiction
        return "failed", None
    if current == "failed":
        return incoming, "success_after_failed"  # a later provider-confirmed success is recorded, and flagged
    return (incoming, None) if _RANK[incoming] > _RANK[current] else (current, None)


_ORDER = {"unknown": 0, "sent": 1, "delivered": 2, "read": 3, "failed": 4}  # tie-break within one provider second


def project_all(observations: list[tuple[str, datetime]]) -> tuple[str, str | None]:
    """The projection as a pure function of the observation set (ADR-027 amendment, Batch 08 §P5.2.2).

    Observations are folded in provider-timestamp order (ties broken by a fixed status order), so the result never
    depends on arrival or processing order: a late-arriving, earlier `sent` cannot hide a later `failed`. The
    conflict reason is the last contradiction met in that order.
    """
    status, conflict = "unknown", None
    for incoming, _stamp in sorted(observations, key=lambda o: (o[1], _ORDER.get(o[0], 0))):
        status, reason = project(status, incoming)
        conflict = reason or conflict
    return status, conflict


def _status(db: Session, item: ProviderEventItem, now: datetime) -> None:
    assert item.provider_message_id is not None and item.provider_timestamp is not None  # noqa: S101  # quarantined otherwise
    incoming = item.normalized_json["status"]
    db.execute(
        insert(ProviderStatusObservation)
        .values(
            id=uuid.uuid4(), organization_id=item.organization_id, provider_connection_id=item.provider_connection_id,
            event_item_id=item.id, provider_message_id=item.provider_message_id, status=incoming,
            error_code=item.normalized_json.get("error_code"), provider_timestamp=item.provider_timestamp,
            observed_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_provider_status_observations_item")
    )  # fmt: skip
    db.execute(
        insert(ProviderMessageStatus)
        .values(
            id=uuid.uuid4(), organization_id=item.organization_id, provider_connection_id=item.provider_connection_id,
            provider_message_id=item.provider_message_id, status="unknown",
            last_provider_timestamp=item.provider_timestamp, conflict=False, observations=1, updated_at=now, version=1,
        )
        .on_conflict_do_nothing(constraint="uq_provider_message_status_wamid")
    )  # fmt: skip
    row = db.scalar(
        select(ProviderMessageStatus)
        .where(
            ProviderMessageStatus.provider_connection_id == item.provider_connection_id,
            ProviderMessageStatus.provider_message_id == item.provider_message_id,
        )
        .with_for_update()
    )
    assert row is not None  # noqa: S101
    # Under the row lock every committed observation is visible (READ COMMITTED), so the last writer projects the
    # whole set: the result is the same whichever worker or delivery order applied the items.
    observed = [
        (str(o.status), o.provider_timestamp)
        for o in db.execute(
            select(ProviderStatusObservation.status, ProviderStatusObservation.provider_timestamp).where(
                ProviderStatusObservation.provider_connection_id == item.provider_connection_id,
                ProviderStatusObservation.provider_message_id == item.provider_message_id,
            )
        )
    ]
    status, conflict = project_all(observed or [(incoming, item.provider_timestamp)])
    row.status, row.observations, row.updated_at, row.version = status, max(len(observed), 1), now, row.version + 1
    row.last_provider_timestamp = max(row.last_provider_timestamp, item.provider_timestamp)
    row.conflict, row.conflict_reason = conflict is not None, conflict


def _inbound(
    db: Session, item: ProviderEventItem, connection: ProviderConnection, now: datetime, keys: Keyring | None = None
) -> None:
    n = item.normalized_json
    assert item.provider_message_id is not None and item.provider_timestamp is not None  # noqa: S101
    org = item.organization_id
    contact = db.scalar(
        select(Contact).where(
            Contact.organization_id == org, Contact.channel == "whatsapp", Contact.key_id == n["sender_key_id"],
            Contact.address_digest == n["sender_digest"],
        )
    )  # fmt: skip
    created = db.scalar(
        insert(ProviderInboundMessage)
        .values(
            id=uuid.uuid4(), organization_id=org, provider_connection_id=connection.id, event_item_id=item.id,
            provider_message_id=item.provider_message_id, sender_key_id=n["sender_key_id"],
            sender_digest=n["sender_digest"], sender_hint=n["sender_hint"],
            contact_id=contact.id if contact else None, assignment="contact" if contact else "unassigned",
            kind=n["kind"], text_length=n.get("text_length"), stop_signal=bool(n.get("stop_signal")),
            provider_timestamp=item.provider_timestamp, received_at=item.created_at,
        )
        .on_conflict_do_nothing(constraint="uq_provider_inbound_wamid")
        .returning(ProviderInboundMessage.id)
    )  # fmt: skip
    if created is None:
        return  # this logical message was already recorded: no second side effect
    inbox.project_inbound(
        db,
        org=org,
        party=inbox.Party(connection.id, n["sender_key_id"], n["sender_digest"], n["sender_hint"]),
        at=item.provider_timestamp,
        message_id=created,
        now=now,
    )  # the P5.4 thread and this message's position in it, in the same transaction as the message
    intent.record_safely(db, created, item, keys, now)  # P6.1: an observation for review; a fault never loses it
    if contact is not None:  # verified service-window provenance only: max(prior, this), never marketing consent
        db.execute(
            insert(ProviderServiceWindow)
            .values(
                id=uuid.uuid4(), organization_id=org, contact_id=contact.id, provider_connection_id=connection.id,
                last_verified_inbound_at=item.provider_timestamp, provider_message_id=item.provider_message_id,
                updated_at=now,
            )
            .on_conflict_do_update(
                constraint="uq_provider_service_windows_contact",
                set_={"last_verified_inbound_at": item.provider_timestamp,
                      "provider_message_id": item.provider_message_id, "updated_at": now},
                where=ProviderServiceWindow.last_verified_inbound_at < item.provider_timestamp,
            )
        )  # fmt: skip
    if n.get("stop_signal"):  # authenticated opt-out: suppress the number (P4.3); never reopened automatically
        _stop(db, connection, n, item.provider_message_id, contact, now, "whatsapp_inbound_stop")


def _stop(
    db: Session, connection: ProviderConnection, n: dict[str, Any], provider_message_id: str | None,
    contact: Contact | None, now: datetime, source: str,
) -> None:  # fmt: skip
    """Suppress a signed opt-out under the current key and, after an ADR-022 key rotation, also under the key of a
    contact stored with an older one (the same person)."""
    targets = [(n["sender_key_id"], n["sender_digest"])]
    older = n.get("sender_older_digests") or {}
    if contact is None and older:
        contact = db.scalar(
            select(Contact).where(
                Contact.organization_id == connection.organization_id, Contact.channel == "whatsapp",
                func.concat(Contact.key_id, ":", Contact.address_digest).in_([f"{k}:{d}" for k, d in older.items()]),
            )
        )  # fmt: skip
        if contact is not None:
            targets.append((contact.key_id, contact.address_digest))
    for key_id, digest in targets:
        _suppress_opt_out(db, connection, provider_message_id, contact, now, source, key_id, digest, n["sender_hint"])


def _suppress_opt_out(
    db: Session, connection: ProviderConnection, provider_message_id: str | None, contact: Contact | None,
    now: datetime, source: str, key_id: str, digest: str, hint: str,
) -> None:  # fmt: skip
    """Insert the P4.3 opt-out suppression for one signed sender digest (idempotent) and audit the first insert."""
    org = connection.organization_id
    suppressed = db.scalar(
        insert(SuppressionEntry)
        .values(
            id=uuid.uuid4(), organization_id=org, channel="whatsapp", key_id=key_id, address_digest=digest,
            address_hint=hint, reason="opt_out", contact_id=contact.id if contact else None,
            created_by=connection.created_by, created_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_suppression_address")
        .returning(SuppressionEntry.id)
    )  # fmt: skip
    if suppressed is not None:
        accountable = Actor(user_id=connection.created_by, organization_id=org, role=Role.OWNER,
                            session_id=uuid.uuid4(), verifier="")  # fmt: skip
        management._audit(
            db, accountable, FixedClock(now), "contact.suppressed",
            contact.id if contact else connection.id,
            {"reason": "opt_out", "source": source, "key_id": key_id, "provider_message_id": provider_message_id},
            target_type="contact" if contact else "provider_connection",
        )  # fmt: skip


def _quarantined_stop(db: Session, connection: ProviderConnection, item: webhook.Item, n: dict[str, Any],
                      now: datetime) -> None:  # fmt: skip
    """A signed STOP parked for its timestamp still suppresses (Batch 08 §4). Nothing else about it is applied:
    no service window, no thread, no intent; the item stays quarantined as evidence."""
    if not (item.item_type == "incoming_message" and n.get("stop_signal") and item.provider_message_id
            and n.get("sender_digest") and n.get("sender_key_id")):  # fmt: skip
        return
    contact = db.scalar(
        select(Contact).where(
            Contact.organization_id == connection.organization_id, Contact.channel == "whatsapp",
            Contact.key_id == n["sender_key_id"], Contact.address_digest == n["sender_digest"],
        )
    )  # fmt: skip
    _stop(db, connection, n, item.provider_message_id, contact, now, "whatsapp_inbound_stop_quarantined")


def handle(db: Session, ctx: job_registry.JobContext, payload: Any, settings: Settings) -> dict[str, Any]:
    org, connection_id = ctx.organization_id, uuid.UUID(str(payload.connection_id))
    connection = db.scalar(
        select(ProviderConnection).where(
            ProviderConnection.organization_id == org, ProviderConnection.id == connection_id
        )
    )
    if connection is None:
        raise job_registry.PermanentJobError("connection_not_found")
    if inbox.purge_expired(db, org, connection_id, ctx.now):  # bounded retention of sealed text (ADR-029)
        db.commit()
    if settings.whatsapp_inbox_paused:  # reversible stop (runbook §1): items stay pending, nothing is lost
        logger.info("whatsapp.inbox_paused", extra={"context": {"connection_id": str(connection_id)}})
        return {"connection_id": str(connection_id), "processed": 0, "failed": 0, "paused": True}
    keys = content.keyring(settings)
    done = failed = 0
    while done + failed < BATCH:
        job_registry.keep_alive(ctx)
        item = db.scalar(
            select(ProviderEventItem)
            .where(
                ProviderEventItem.organization_id == org,
                ProviderEventItem.provider_connection_id == connection_id,
                ProviderEventItem.processing_status == "pending",
            )
            .order_by(ProviderEventItem.arrival_seq)  # Meta's delivery order
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if item is None:
            break
        item_id = item.id
        try:
            if item.item_type == "delivery_status":
                _status(db, item, ctx.now)
            elif item.item_type == "incoming_message":
                _inbound(db, item, connection, ctx.now, keys)
            item.processing_status, item.processed_at, item.attempts = "processed", ctx.now, item.attempts + 1
            db.commit()  # the domain change and the processed marker, together
            done += 1
        except (DependencyUnavailable, *_DB_TRANSIENT):  # deadlock, lost connection: retried, never parked
            db.rollback()
            raise job_registry.TransientJobError("storage_unavailable") from None
        except Exception:  # a poison item is parked, never retried forever and never blocking the rest
            db.rollback()
            logger.exception("whatsapp.inbox_item_failed", extra={"context": {"item_id": str(item_id)}})
            db.execute(
                update(ProviderEventItem)
                .where(ProviderEventItem.id == item_id, ProviderEventItem.processing_status == "pending")
                .values(processing_status="failed", error_class="unknown", attempts=ProviderEventItem.attempts + 1)
            )
            db.commit()
            failed += 1
    if done + failed >= BATCH and _pending(db, org, connection_id):  # a large backlog: continue, never strand it
        job_service.enqueue_job(
            db, organization_id=org, environment=settings.environment, job_type=JOB_TYPE, schema_version=JOB_VERSION,
            payload={"connection_id": str(connection_id)},
            idempotency_key=f"provider_inbox.continue.{connection_id}.{ctx.job_id}", clock=FixedClock(ctx.now),
        )  # fmt: skip
        db.commit()
    return {"connection_id": str(connection_id), "processed": done, "failed": failed}


def _pending(db: Session, org: uuid.UUID, connection_id: uuid.UUID) -> int:
    return int(
        db.scalar(
            select(func.count())
            .select_from(ProviderEventItem)
            .where(
                ProviderEventItem.organization_id == org,
                ProviderEventItem.provider_connection_id == connection_id,
                ProviderEventItem.processing_status == "pending",
            )
        )
        or 0
    )


def requeue_failed(db: Session, *, actor: Actor, clock: Clock, settings: Settings) -> dict[str, int]:
    """Owner-only: put items parked as `failed` back to `pending` and enqueue processing (bounded, audited).

    It also resumes a `pending` backlog with no live job (a job consumed while paused, or one that died after its
    retries). Processing is idempotent per logical item, so a requeue never duplicates a message or a side effect.
    """
    account_service._require(actor, Capability.ADMINISTER)
    org = actor.organization_id
    connection = db.scalar(select(ProviderConnection).where(ProviderConnection.organization_id == org))
    if connection is None:
        raise NotFound()
    now = clock.now()
    ids = list(
        db.scalars(
            select(ProviderEventItem.id)
            .where(ProviderEventItem.organization_id == org, ProviderEventItem.provider_connection_id == connection.id,
                   ProviderEventItem.processing_status == "failed")
            .limit(REQUEUE_LIMIT)
            .with_for_update()
        )
    )  # fmt: skip
    if ids:
        db.execute(
            update(ProviderEventItem)
            .where(ProviderEventItem.id.in_(ids))
            .values(processing_status="pending", error_class=None)
        )
    pending = _pending(db, org, connection.id)
    if pending:
        job_service.enqueue_job(
            db, organization_id=org, environment=settings.environment, job_type=JOB_TYPE, schema_version=JOB_VERSION,
            payload={"connection_id": str(connection.id)},
            idempotency_key=f"provider_inbox.requeue.{connection.id}.{int(now.timestamp() * 1000)}", clock=clock,
        )  # fmt: skip
    management._audit(db, actor, clock, "whatsapp.inbox_requeued", connection.id,
                      {"items": len(ids), "pending": pending}, target_type="provider_connection")  # fmt: skip
    db.commit()
    return {"requeued": len(ids)}
