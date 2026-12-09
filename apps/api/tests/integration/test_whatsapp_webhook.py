"""P5.2 acceptance WAHOOK-01..10 (API + Postgres + the P1.5 runner). Signed with a test secret over exact bytes.

Synthetic, zero-filled numbers only. No Graph call is possible from any code path exercised here.
"""

import hashlib
import hmac
import json
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError

from app.contacts.models import Contact, SuppressionEntry
from app.jobs.models import Job
from app.whatsapp import inbox, service
from app.whatsapp.models import (
    ProviderEventItem,
    ProviderInboundMessage,
    ProviderMessageStatus,
    ProviderServiceWindow,
    ProviderStatusObservation,
    ProviderWebhookEnvelope,
)
from tests.conftest import FIXED_NOW
from tests.integration.auth_helpers import db, logged_in, mutation_headers
from tests.integration.test_campaigns import plain_account
from tests.integration.test_eligibility import add_contact
from tests.integration.test_research import Org, worker

pytestmark = pytest.mark.usefixtures("app")
URL = "/api/v1/integrations/whatsapp/webhook"
WABA, PHONE = "100000000000001", "200000000000002"
SECRET = "synthetic-app-secret-for-tests-0123456789"
VERIFY = "synthetic-verify-token-0123456789"
KNOWN, STRANGER = "920000000101", "920000000555"


@pytest.fixture
def org(app: FastAPI) -> Org:
    app.state.settings = app.state.settings.model_copy(
        update={
            "whatsapp_mode": "contract_test", "whatsapp_waba_id": WABA, "whatsapp_phone_number_id": PHONE,
            "whatsapp_app_secret": SecretStr(SECRET), "whatsapp_verify_token": SecretStr(VERIFY),
        }
    )  # fmt: skip
    org = Org(app)
    with db(app) as session:
        service.bind_connection(session, actor=org.actor, clock=app.state.clock, settings=app.state.settings)
    return org


@pytest.fixture
def operator(client: TestClient, org: Org) -> str:
    return logged_in(client, "operator@r.example")


def ts(minutes_ago: float) -> str:
    return str(int((FIXED_NOW - timedelta(minutes=minutes_ago)).timestamp()))


def message(
    wamid: str, sender: str = KNOWN, text: str | None = "hello", minutes_ago: float = 2, kind: str = "text"
) -> dict[str, Any]:
    body: dict[str, Any] = {"from": sender, "id": wamid, "timestamp": ts(minutes_ago), "type": kind}
    if kind == "text":
        body["text"] = {"body": text}
    return body


def status(wamid: str, state: str, minutes_ago: float, code: int | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"id": wamid, "status": state, "timestamp": ts(minutes_ago), "recipient_id": KNOWN}
    if code is not None:
        body["errors"] = [{"code": code, "title": "synthetic"}]
    return body


def change(
    messages: tuple[dict[str, Any], ...] = (), statuses: tuple[dict[str, Any], ...] = (), phone: str = PHONE,
    field: str = "messages",
) -> dict[str, Any]:  # fmt: skip
    return {
        "field": field,
        "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "15550000000", "phone_number_id": phone},
            "contacts": [{"profile": {"name": "Synthetic Sender"}, "wa_id": KNOWN}],
            "messages": list(messages),
            "statuses": list(statuses),
        },
    }


def envelope(*changes: dict[str, Any], waba: str = WABA) -> dict[str, Any]:
    return {"object": "whatsapp_business_account", "entry": [{"id": waba, "changes": list(changes)}]}


def sign(raw: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def post(client: TestClient, body: dict[str, Any] | bytes, signature: str | None = None, **headers: str) -> Any:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return client.post(
        URL,
        content=raw,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": signature or sign(raw), **headers},
    )


def count(app: FastAPI, model: type[Any], **where: Any) -> int:
    with db(app) as session:
        query = select(func.count()).select_from(model)
        for name, value in where.items():
            query = query.where(getattr(model, name) == value)
        return int(session.scalar(query) or 0)


def drain(app: FastAPI) -> None:
    while [o for o in worker(app).run_once() if o.status == "succeeded"]:
        pass


def evaluate(client: TestClient, csrf: str, contact: str, purpose: str) -> dict[str, Any]:
    body = {"contact_id": contact, "purpose": purpose}
    result: dict[str, Any] = client.post(
        "/api/v1/channel-eligibility/evaluate", json=body, headers=mutation_headers(csrf)
    ).json()
    return result


def known_contact(app: FastAPI, client: TestClient, org: Org, operator: str) -> str:
    account = plain_account(app, org, "Inbound School (Synthetic)")
    created = add_contact(client, operator, account, "+92 000 0000101")
    assert created.status_code == 201, created.text
    contact: str = created.json()["id"]
    return contact


# --- WAHOOK-01 -----------------------------------------------------------------------------------------------------


def test_wahook_01_get_challenge_only_for_the_verify_token(
    app: FastAPI, client: TestClient, org: Org, json_logs: Any
) -> None:
    ok = client.get(URL, params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "1158201444"})
    assert (ok.status_code, ok.text, ok.headers["content-type"].split(";")[0]) == (200, "1158201444", "text/plain")
    for params in (
        {"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "1"},
        {"hub.mode": "unsubscribe", "hub.verify_token": VERIFY, "hub.challenge": "1"},
        {"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "<script>"},
        {"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "x" * 129},
        {"hub.mode": "subscribe", "hub.challenge": "1"},
    ):
        refused = client.get(URL, params=params)
        assert refused.status_code == 403 and refused.text == "", params
    app.state.settings = app.state.settings.model_copy(update={"whatsapp_verify_token": None})
    assert (
        client.get(URL, params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "1"}).status_code
        == 403
    )
    assert VERIFY not in json.dumps(json_logs(), default=str)  # request logs record the path, not the query


# --- WAHOOK-02 -----------------------------------------------------------------------------------------------------


def test_wahook_02_only_an_exactly_signed_body_is_stored(app: FastAPI, client: TestClient, org: Org) -> None:
    raw = json.dumps(envelope(change(messages=(message("wamid.SYN0000000001"),)))).encode()
    accepted = post(client, raw)
    assert accepted.status_code == 200 and accepted.json()["accepted"] == 1
    tampered = raw.replace(b"hello", b"hellp")
    assert post(client, tampered, signature=sign(raw)).status_code == 401  # one changed byte
    assert post(client, raw, signature=sign(raw, "another-secret-0123456789")).status_code == 401
    assert post(client, raw, signature="sha1=" + "0" * 40).status_code == 401
    assert post(client, raw, signature="sha256=nothex").status_code == 401
    unsigned = client.post(URL, content=raw, headers={"Content-Type": "application/json"})
    assert unsigned.status_code == 401
    assert (count(app, ProviderWebhookEnvelope), count(app, ProviderEventItem)) == (1, 1)  # nothing forged stored
    app.state.settings = app.state.settings.model_copy(update={"whatsapp_app_secret": None})
    assert post(client, raw).status_code == 503  # fail closed when nothing can be verified


# --- WAHOOK-03 -----------------------------------------------------------------------------------------------------


def test_wahook_03_mixed_batch_items_land_on_the_right_connection(
    app: FastAPI, client: TestClient, org: Org, operator: str
) -> None:
    known_contact(app, client, org, operator)
    foreign = change(messages=(message("wamid.SYN0000000011"),), phone="200000000999")
    body = {
        "object": "whatsapp_business_account",
        "entry": [
            {"id": WABA, "changes": [
                change(messages=(message("wamid.SYN0000000010"),), statuses=(status("wamid.SYNOUT000001", "sent", 3),)),
                change(statuses=(status("wamid.SYNOUT000001", "delivered", 2),)),
            ]},
            {"id": "100000000999", "changes": [foreign]},
        ],
    }  # fmt: skip
    received = post(client, body)
    assert received.status_code == 200 and received.json()["accepted"] == 3
    with db(app) as session:
        envelope_row = session.scalar(select(ProviderWebhookEnvelope))
        assert envelope_row is not None and envelope_row.counts_json["unmapped"] == 1  # never attached anywhere
        items = list(session.scalars(select(ProviderEventItem)))
    assert {i.organization_id for i in items} == {org.id} and len(items) == 3
    drain(app)
    assert count(app, ProviderInboundMessage) == 1 and count(app, ProviderStatusObservation) == 2
    with db(app) as session:
        projection = session.scalar(select(ProviderMessageStatus))
    assert projection is not None and (projection.status, projection.observations) == ("delivered", 2)


# --- WAHOOK-04 -----------------------------------------------------------------------------------------------------


def test_wahook_04_redelivery_and_overlap_yield_one_logical_message(app: FastAPI, client: TestClient, org: Org) -> None:
    first = envelope(change(messages=(message("wamid.SYN0000000020", sender=STRANGER),)))
    assert post(client, first).json()["accepted"] == 1
    assert post(client, first).json()["accepted"] == 0  # exact retry
    overlap = envelope(change(messages=(message("wamid.SYN0000000020", sender=STRANGER),
                                        message("wamid.SYN0000000021", sender=STRANGER))))  # fmt: skip
    assert post(client, overlap).json()["accepted"] == 1
    drain(app)
    drain(app)
    assert count(app, ProviderInboundMessage) == 2 and count(app, ProviderEventItem) == 2
    assert count(app, ProviderWebhookEnvelope) == 3  # every delivery is audited, items are not duplicated


# --- WAHOOK-05 -----------------------------------------------------------------------------------------------------


def test_wahook_05_no_2xx_before_a_durable_commit(
    app: FastAPI, client: TestClient, org: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = envelope(change(messages=(message("wamid.SYN0000000030", sender=STRANGER),)))
    real_receive = inbox.receive

    def database_down(*_a: Any, **_k: Any) -> Any:
        raise OperationalError("INSERT", {}, Exception("connection refused"))

    monkeypatch.setattr(inbox, "receive", database_down)
    refused = post(client, body)
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "storage_unavailable"
    assert count(app, ProviderEventItem) == 0
    monkeypatch.setattr(inbox, "receive", real_receive)
    assert post(client, body).status_code == 200  # Meta's retry is accepted once storage is back
    assert count(app, ProviderEventItem) == 1


# --- WAHOOK-06 -----------------------------------------------------------------------------------------------------


def test_wahook_06_worker_crash_and_racing_workers_project_exactly_once(
    app: FastAPI, client: TestClient, org: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(6):
        post(client, envelope(change(messages=(message(f"wamid.SYN00000004{n}", sender=STRANGER),))))
    real_inbound = inbox._inbound
    crashed: list[bool] = []

    def crash_once(*args: Any) -> None:
        if not crashed:
            crashed.append(True)
            from app.core.errors import DependencyUnavailable  # noqa: PLC0415

            raise DependencyUnavailable()  # dies before commit: the item must stay pending
        real_inbound(*args)

    monkeypatch.setattr(inbox, "_inbound", crash_once)
    first = worker(app).run_once()
    assert "retry_wait" in [o.status for o in first]  # the crashed attempt is retried, nothing half-applied
    assert count(app, ProviderInboundMessage) == count(app, ProviderEventItem, processing_status="processed")
    monkeypatch.setattr(inbox, "_inbound", real_inbound)
    app.state.clock.advance(timedelta(minutes=5))
    outcomes: list[str] = []
    barrier = threading.Barrier(2)

    def race(name: str) -> None:
        one_job = worker(app, name)
        one_job.batch = 1  # each worker claims its own job: both really run at the same time
        barrier.wait(timeout=10)
        outcomes.extend(o.status for o in one_job.run_once())

    threads = [threading.Thread(target=race, args=(f"worker-{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(outcomes) == 2  # both workers claimed and ran a job concurrently
    drain(app)
    assert count(app, ProviderInboundMessage) == 6 and count(app, ProviderEventItem, processing_status="processed") == 6


# --- WAHOOK-07 -----------------------------------------------------------------------------------------------------


def test_wahook_07_out_of_order_and_conflicting_statuses_never_falsely_regress(
    app: FastAPI, client: TestClient, org: Org
) -> None:
    wamid, other = "wamid.SYNOUT000070", "wamid.SYNOUT000071"
    for state, minutes in (("read", 1), ("sent", 3), ("delivered", 2)):  # arrival order differs from provider order
        post(client, envelope(change(statuses=(status(wamid, state, minutes),))))
        drain(app)
    post(client, envelope(change(statuses=(status(wamid, "failed", 0.5, code=131026),))))
    post(client, envelope(change(statuses=(status(other, "failed", 4, code=131049),))))
    post(client, envelope(change(statuses=(status(other, "delivered", 3),))))
    drain(app)
    with db(app) as session:
        rows = {r.provider_message_id: r for r in session.scalars(select(ProviderMessageStatus))}
        observed = list(session.scalars(select(ProviderStatusObservation.status).where(
            ProviderStatusObservation.provider_message_id == wamid)))  # fmt: skip
    assert sorted(observed) == ["delivered", "failed", "read", "sent"]  # every genuine observation is kept
    assert (rows[wamid].status, rows[wamid].conflict, rows[wamid].conflict_reason) == (
        "read", True, "failed_after_delivered",
    )  # fmt: skip
    assert (rows[other].status, rows[other].conflict_reason) == ("delivered", "success_after_failed")


# --- WAHOOK-08 -----------------------------------------------------------------------------------------------------


def test_wahook_08_wrong_binding_shape_size_and_type_are_contained(app: FastAPI, client: TestClient, org: Org) -> None:
    Org(app, "Other Org", "o")
    assert (
        post(client, envelope(change(messages=(message("wamid.SYN0000000080"),)), waba="100000000000999")).json()[
            "accepted"
        ]
        == 0
    )  # right phone, wrong WABA: unmapped
    assert (
        post(client, envelope(change(messages=(message("wamid.SYN0000000081"),), phone="200000000000999"))).json()[
            "accepted"
        ]
        == 0
    )  # unconfigured phone
    assert post(client, {"object": "page", "entry": []}).status_code == 200  # signed but foreign: quarantined
    assert post(client, b"[1, 2").status_code == 200
    assert post(client, b"x" * (256 * 1024 + 1)).status_code == 413
    plain = {"Content-Type": "text/plain", "X-Hub-Signature-256": sign(b"{}")}
    assert client.post(URL, content=b"{}", headers=plain).status_code == 415
    sticker_change = change(messages=(message("wamid.SYN0000000082", kind="sticker"),))
    unsupported = post(client, envelope(change(field="account_update"), sticker_change))
    assert unsupported.status_code == 200
    drain(app)
    with db(app) as session:
        quarantined = list(session.scalars(select(ProviderWebhookEnvelope.quarantine_reason).where(
            ProviderWebhookEnvelope.parse_status == "quarantined")))  # fmt: skip
        sticker = session.scalar(select(ProviderInboundMessage))
        orgs = set(session.scalars(select(ProviderEventItem.organization_id)))
    assert {"webhook_unmapped", "object_unsupported", "payload_invalid"} <= set(quarantined)
    assert count(app, ProviderEventItem, processing_status="quarantined") == 1  # the account_update change
    assert sticker is not None and sticker.kind == "unsupported"
    assert orgs == {org.id}  # nothing ever attached to the other organization


# --- WAHOOK-09 -----------------------------------------------------------------------------------------------------


def test_wahook_09_verified_inbound_sets_only_service_window_provenance(
    app: FastAPI, client: TestClient, org: Org, operator: str
) -> None:
    contact = known_contact(app, client, org, operator)
    contacts_before = count(app, Contact)
    first = (
        message("wamid.SYN0000000090", minutes_ago=30),
        message("wamid.SYN0000000091", sender=STRANGER, minutes_ago=5),
    )
    post(client, envelope(change(messages=first)))
    post(client, envelope(change(messages=(message("wamid.SYN0000000092", minutes_ago=60),))))  # older, later
    future = post(client, envelope(change(messages=(message("wamid.SYN0000000093", minutes_ago=-60),))))
    assert future.json()["accepted"] == 0  # a future timestamp never extends a window
    drain(app)
    with db(app) as session:
        window = session.scalar(select(ProviderServiceWindow))
        stranger = session.scalar(select(ProviderInboundMessage).where(
            ProviderInboundMessage.provider_message_id == "wamid.SYN0000000091"))  # fmt: skip
    assert window is not None and window.last_verified_inbound_at == FIXED_NOW - timedelta(
        minutes=30
    )  # max, not latest
    assert stranger is not None and (stranger.assignment, stranger.contact_id) == ("unassigned", None)
    assert count(app, Contact) == contacts_before  # an unknown sender never becomes a contact or an account
    reply = evaluate(client, operator, contact, "service_reply")
    assert reply["decision"] == "allow_for_simulation" and reply["live_send_authorized"] is False
    marketing = evaluate(client, operator, contact, "marketing")
    assert "no_opt_in_permission" in [r["code"] for r in marketing["reasons"]]  # inbound is never consent
    stops = (message("wamid.SYN0000000094", text="STOP", minutes_ago=1),
             message("wamid.SYN0000000095", sender=STRANGER, text="unsubscribe"))  # fmt: skip
    post(client, envelope(change(messages=stops)))
    drain(app)
    with db(app) as session:
        suppressions = list(session.scalars(select(SuppressionEntry)))
    assert len(suppressions) == 2 and {s.reason for s in suppressions} == {"opt_out"}
    assert {str(s.contact_id) if s.contact_id else None for s in suppressions} == {contact, None}
    stopped = evaluate(client, operator, contact, "service_reply")
    assert stopped["decision"] == "deny" and "suppressed" in [r["code"] for r in stopped["reasons"]]


# --- WAHOOK-10 -----------------------------------------------------------------------------------------------------


def test_wahook_10_constant_time_safe_logs_bounded_latency_and_zero_outbound(
    app: FastAPI, client: TestClient, org: Org, json_logs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.egress import https_client  # noqa: PLC0415

    def no_egress(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the webhook path must never build an egress client")

    monkeypatch.setattr(https_client.PinnedHttpsClient, "__init__", no_egress)
    body = envelope(change(messages=(message("wamid.SYN0000000100", sender=STRANGER, text="secret school detail"),)))
    started = time.perf_counter()
    assert post(client, body).status_code == 200
    assert time.perf_counter() - started < 2.0  # the 200 waits only for the durable commit, not for processing
    drain(app)
    logs = json.dumps(json_logs(), default=str)
    for secret in (SECRET, VERIFY, "secret school detail", STRANGER, "+" + STRANGER):
        assert secret not in logs, secret
    source = (Path(inbox.__file__).parent / "webhook.py").read_text()
    assert "hmac.compare_digest" in source and source.count("compare_digest") >= 2
    with db(app) as session:
        job_types = set(session.scalars(select(Job.job_type)))
        stored = json.dumps([i.normalized_json for i in session.scalars(select(ProviderEventItem))])
    assert job_types == {"provider_inbox.process"}  # the only job: inbound processing, never a send
    assert "secret school detail" not in stored and STRANGER not in stored  # no body text, no raw number


# --- audit additions -----------------------------------------------------------------------------------------------


def test_wahook_09_invalid_and_stale_timestamps_are_quarantined_and_unknown_status_never_regresses(
    app: FastAPI, client: TestClient, org: Org
) -> None:
    bad = message("wamid.SYNTS0000001")
    bad["timestamp"] = "not-a-time"
    stale = message("wamid.SYNTS0000002", minutes_ago=9 * 24 * 60)  # older than Meta's 7-day retry window
    post(client, envelope(change(messages=(bad, stale))))
    post(client, envelope(change(statuses=(status("wamid.SYNOUT0000090", "delivered", 2),))))
    weird = status("wamid.SYNOUT0000090", "delivered", 1)
    weird["status"] = "deleted"  # a status this version does not know
    post(client, envelope(change(statuses=(weird,))))
    drain(app)
    with db(app) as session:
        reasons = sorted(str(r) for r in session.scalars(select(ProviderEventItem.error_class).where(
            ProviderEventItem.processing_status == "quarantined")))  # fmt: skip
        projection = session.scalar(select(ProviderMessageStatus.status))
    assert reasons == ["timestamp_invalid", "timestamp_stale"]
    assert count(app, ProviderInboundMessage) == 0 and projection == "delivered"  # unknown never downgrades


def test_wahook_08_an_oversized_batch_is_refused_whole_never_acknowledged_and_truncated(
    app: FastAPI, client: TestClient, org: Org
) -> None:
    many = tuple(message(f"wamid.SYNBIG{n:06d}") for n in range(101))  # over the per-change item limit
    assert post(client, envelope(change(messages=many))).status_code == 413
    entries = {"object": "whatsapp_business_account",
               "entry": [{"id": WABA, "changes": [change()]} for _ in range(51)]}  # fmt: skip
    assert post(client, entries).status_code == 413
    assert (count(app, ProviderWebhookEnvelope), count(app, ProviderEventItem)) == (0, 0)  # nothing stored


def test_wahook_10_a_burst_of_signed_deliveries_is_stored_once_each_within_bounds(
    app: FastAPI, client: TestClient, org: Org
) -> None:
    timings: list[float] = []

    def deliver(n: int) -> None:
        local = TestClient(app, raise_server_exceptions=False)
        started = time.perf_counter()
        assert post(local, envelope(change(messages=(message(f"wamid.SYNBURST{n:04d}", sender=STRANGER),)))
                    ).status_code == 200  # fmt: skip
        timings.append(time.perf_counter() - started)

    workers = [threading.Thread(target=deliver, args=(n,)) for n in range(40)]
    for t in workers:
        t.start()
    for t in workers:
        t.join(timeout=60)
    assert len(timings) == 40 and max(timings) < 10.0 and sorted(timings)[int(0.95 * 40) - 1] < 5.0
    drain(app)
    assert (
        count(app, ProviderInboundMessage) == 40 and count(app, ProviderEventItem, processing_status="processed") == 40
    )


def test_wahook_06_a_deadlock_is_retried_and_a_pause_or_requeue_loses_nothing(
    app: FastAPI, client: TestClient, org: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError as SAOperationalError  # noqa: PLC0415

    post(client, envelope(change(messages=(message("wamid.SYNPAUSE0001", sender=STRANGER),))))
    monkeypatch.setenv("HERMECIOUS_WHATSAPP_INBOX_PAUSED", "true")  # the worker reads its own settings
    drain(app)
    assert count(app, ProviderEventItem, processing_status="pending") == 1  # paused: stored, not processed
    monkeypatch.delenv("HERMECIOUS_WHATSAPP_INBOX_PAUSED")
    real_inbound = inbox._inbound

    def deadlock(*args: Any) -> None:
        raise SAOperationalError("UPDATE", {}, Exception("deadlock detected"))

    monkeypatch.setattr(inbox, "_inbound", deadlock)
    post(client, envelope(change(messages=(message("wamid.SYNPAUSE0002", sender=STRANGER),))))
    assert "retry_wait" in [o.status for o in worker(app).run_once()]  # transient: retried, never parked
    assert count(app, ProviderEventItem, processing_status="failed") == 0
    monkeypatch.setattr(inbox, "_inbound", real_inbound)
    with db(app) as session:  # a genuinely poisoned item was parked earlier
        session.execute(text("UPDATE provider_event_items SET processing_status = 'failed', error_class = 'unknown'"
                             " WHERE provider_message_id = 'wamid.SYNPAUSE0001'"))  # fmt: skip
        session.commit()
    owner = TestClient(app, raise_server_exceptions=False)
    csrf = logged_in(owner, "owner@r.example")
    url = "/api/v1/integrations/whatsapp/inbox/requeue"
    operator = TestClient(app, raise_server_exceptions=False)
    assert operator.post(url, headers=mutation_headers(logged_in(operator, "operator@r.example"))).status_code == 403
    assert owner.post(url, headers=mutation_headers(csrf)).json() == {"requeued": 1}
    app.state.clock.advance(timedelta(minutes=5))
    drain(app)
    assert count(app, ProviderInboundMessage) == 2 and count(app, ProviderEventItem, processing_status="processed") == 2


def test_wahook_fixture_files_parse_as_specified(app: FastAPI, client: TestClient, org: Org) -> None:
    fixtures = Path(__file__).parents[1] / "fixtures" / "whatsapp"
    challenge = (fixtures / "webhook_get_challenge.txt").read_text().strip()
    app.state.settings = app.state.settings.model_copy(update={"whatsapp_verify_token": SecretStr(VERIFY)})
    ok = client.get(URL, params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": challenge})
    assert ok.text == challenge
    for name in ("webhook_inbound_text.json", "webhook_status_sent.json", "webhook_status_read.json",
                 "webhook_status_delivered.json", "webhook_status_failed.json", "webhook_batch_mixed.json",
                 "webhook_wrong_waba.json"):  # fmt: skip
        assert post(client, (fixtures / name).read_bytes()).status_code == 200, name
    drain(app)
    with db(app) as session:
        projection = session.scalar(select(ProviderMessageStatus).where(
            ProviderMessageStatus.provider_message_id == "wamid.FIXTUREOUT00000001"))  # fmt: skip
        quarantined = set(session.scalars(select(ProviderWebhookEnvelope.quarantine_reason)))
    assert count(app, ProviderInboundMessage) == 2  # the text message and the mixed batch's own-phone message
    assert projection is not None and (projection.status, projection.conflict_reason) == (
        "read", "failed_after_delivered",
    )  # fmt: skip
    assert "webhook_unmapped" in quarantined  # the wrong-WABA delivery stored no tenant data


# --- Audit follow-ups (G12) ----------------------------------------------------------------------------------------


def test_audit_an_opt_out_survives_a_contact_key_rotation(
    app: FastAPI, client: TestClient, org: Org, operator: str
) -> None:
    """ADR-022 rotation: an opt-out stored under one key must suppress the same number under any listed key."""
    contact = known_contact(app, client, org, operator)  # stored under the original key
    post(client, envelope(change(messages=(message("wamid.SYN0000000300", sender=STRANGER, text="STOP"),))))
    drain(app)  # a stranger opts out before the rotation: suppressed under the original key, no contact
    secrets = app.state.settings.contact_hmac_secrets
    assert secrets is not None
    original = secrets.get_secret_value()
    app.state.settings = app.state.settings.model_copy(
        update={"contact_hmac_secrets": SecretStr("rot2:" + "r" * 40 + "," + original)}
    )
    # 1. The known contact (old key) sends STOP after the rotation: the contact itself is suppressed.
    post(client, envelope(change(messages=(message("wamid.SYN0000000301", text="STOP", minutes_ago=1),))))
    drain(app)
    stopped = evaluate(client, operator, contact, "service_reply")
    assert stopped["decision"] == "deny" and "suppressed" in [r["code"] for r in stopped["reasons"]]
    with db(app) as session:
        rows = list(session.scalars(select(SuppressionEntry).where(SuppressionEntry.contact_id.is_not(None))))
    assert {(str(r.contact_id), r.key_id) for r in rows} == {(contact, "rot2"), (contact, original.split(":")[0])}
    # 2. The stranger becomes a contact after the rotation (new key): the earlier opt-out still applies.
    account = plain_account(app, org, "Stranger School (Synthetic)")
    created = add_contact(client, operator, account, "+92 000 0000555")
    assert created.status_code == 201, created.text
    later = evaluate(client, operator, created.json()["id"], "marketing")
    assert later["decision"] == "deny" and "suppressed" in [r["code"] for r in later["reasons"]]
    view = client.get(f"/api/v1/contacts/{created.json()['id']}").json()
    assert view["suppressed"] and view["suppression"]["reason"] == "opt_out"


# --- audit G13 additions ---------------------------------------------------------------------------------------------


def test_wahook_08_signed_pathological_bodies_never_500_and_never_lose_a_sibling_stop(
    app: FastAPI, client: TestClient, org: Org
) -> None:  # F150
    for n, stamp in enumerate(("99999999999999", "-99999999999999", "999999999999999999999")):
        bad = message(f"wamid.SYNOOR00000{n}", sender=STRANGER)
        bad["timestamp"] = stamp
        stop = message(f"wamid.SYNOORSTOP0{n}", text="STOP")
        response = post(client, envelope(change(messages=(stop, bad))))
        assert (response.status_code, response.json()["accepted"]) == (200, 1), stamp
    deep = b"[" * 100_000 + b"]" * 100_000
    long_int = b'{"object": "whatsapp_business_account", "entry": [' + b"9" * 5000 + b"]}"
    for raw in (deep, long_int):
        response = post(client, raw)
        assert (response.status_code, response.json()["accepted"]) == (200, 0)
    drain(app)
    with db(app) as session:
        reasons = [str(r) for r in session.scalars(select(ProviderWebhookEnvelope.quarantine_reason).where(
            ProviderWebhookEnvelope.parse_status == "quarantined"))]  # fmt: skip
        parked = list(session.scalars(select(ProviderEventItem.error_class).where(
            ProviderEventItem.processing_status == "quarantined")))  # fmt: skip
    assert reasons == ["payload_invalid", "payload_invalid"]
    assert parked == ["timestamp_invalid"] * 3  # each bad sibling is parked as evidence
    assert count(app, ProviderInboundMessage) == 3 and count(app, SuppressionEntry) == 1  # the STOP was honoured


def test_wahook_07_a_late_arriving_earlier_sent_never_hides_a_later_failed(
    app: FastAPI, client: TestClient, org: Org
) -> None:  # F151
    wamid = "wamid.SYNOUT000072"
    post(client, envelope(change(statuses=(status(wamid, "failed", 1, code=131026),))))  # provider time T+
    drain(app)
    post(client, envelope(change(statuses=(status(wamid, "sent", 3),))))  # provider time T, delivered later
    drain(app)
    with db(app) as session:
        row = session.scalar(select(ProviderMessageStatus).where(ProviderMessageStatus.provider_message_id == wamid))
    assert row is not None and (row.status, row.conflict, row.conflict_reason, row.observations) == (
        "failed", False, None, 2,
    )  # fmt: skip


def test_wahook_06_a_delivery_over_one_job_batch_is_fully_processed_without_another_delivery(
    app: FastAPI, client: TestClient, org: Org
) -> None:  # F152
    total = inbox.BATCH + 10
    changes = [
        change(statuses=tuple(status(f"wamid.SYNMANY{n:06d}", "sent", 2) for n in range(start, min(start + 70, total))))
        for start in range(0, total, 70)
    ]
    assert post(client, envelope(*changes)).json()["accepted"] == total
    drain(app)
    assert count(app, ProviderEventItem, processing_status="processed") == total
    assert count(app, ProviderEventItem, processing_status="pending") == 0
    assert count(app, ProviderMessageStatus) == total


def test_wahook_06_requeue_resumes_a_pending_backlog_left_by_a_pause_or_a_dead_job(
    app: FastAPI, client: TestClient, org: Org, monkeypatch: pytest.MonkeyPatch
) -> None:  # F152
    from app.core.errors import DependencyUnavailable  # noqa: PLC0415

    owner = TestClient(app, raise_server_exceptions=False)
    csrf = logged_in(owner, "owner@r.example")
    url = "/api/v1/integrations/whatsapp/inbox/requeue"
    post(client, envelope(change(messages=(message("wamid.SYNRESUME001", sender=STRANGER),))))
    monkeypatch.setenv("HERMECIOUS_WHATSAPP_INBOX_PAUSED", "true")
    drain(app)  # the job is consumed while paused
    monkeypatch.delenv("HERMECIOUS_WHATSAPP_INBOX_PAUSED")
    drain(app)
    assert count(app, ProviderEventItem, processing_status="pending") == 1  # stranded: no job left
    assert owner.post(url, headers=mutation_headers(csrf)).json() == {"requeued": 0}  # nothing was failed...
    drain(app)
    assert count(app, ProviderInboundMessage) == 1  # ...but the pending backlog was resumed
    real_inbound = inbox._inbound

    def storage_down(*_args: Any) -> None:
        raise DependencyUnavailable()

    monkeypatch.setattr(inbox, "_inbound", storage_down)
    post(client, envelope(change(messages=(message("wamid.SYNRESUME002", sender=STRANGER),))))
    for _ in range(10):  # every attempt fails transiently until the job is dead
        worker(app).run_once()
        app.state.clock.advance(timedelta(hours=1))
    with db(app) as session:
        dead = list(session.scalars(select(Job.status).where(Job.job_type == inbox.JOB_TYPE, Job.status == "dead")))
    assert dead == ["dead"] and count(app, ProviderEventItem, processing_status="pending") == 1
    monkeypatch.setattr(inbox, "_inbound", real_inbound)
    owner.cookies.clear()  # hours passed on the fixed clock: sign in again
    csrf = logged_in(owner, "owner@r.example")
    assert owner.post(url, headers=mutation_headers(csrf)).json() == {"requeued": 0}
    drain(app)
    assert count(app, ProviderInboundMessage) == 2 and count(app, ProviderEventItem, processing_status="pending") == 0


def test_wahook_09_a_signed_stop_parked_for_its_timestamp_still_suppresses(
    app: FastAPI, client: TestClient, org: Org, operator: str
) -> None:  # F153
    contact = known_contact(app, client, org, operator)
    future = message("wamid.SYNQSTOP0001", text="STOP", minutes_ago=-60)  # clock skew: 1 h ahead
    missing = message("wamid.SYNQSTOP0002", sender=STRANGER, text="unsubscribe")
    del missing["timestamp"]
    not_stop = message("wamid.SYNQSTOP0003", sender="920000000777", text="hello", minutes_ago=-60)
    received = post(client, envelope(change(messages=(future, missing, not_stop))))
    assert received.json()["accepted"] == 0  # all three are parked as evidence
    assert post(client, envelope(change(messages=(future, missing, not_stop)))).json()["accepted"] == 0  # redelivery
    drain(app)
    with db(app) as session:
        suppressions = list(session.scalars(select(SuppressionEntry)))
        audits = session.scalar(text(
            "SELECT count(*) FROM action_audits WHERE action_type = 'contact.suppressed'"
            " AND details_json->>'source' = 'whatsapp_inbound_stop_quarantined'"
        ))  # fmt: skip
    assert len(suppressions) == 2 and {s.reason for s in suppressions} == {"opt_out"}
    assert {str(s.contact_id) if s.contact_id else None for s in suppressions} == {contact, None}
    assert audits == 2  # one audit per new suppression, none for the redelivery
    assert count(app, ProviderEventItem, processing_status="quarantined") == 3
    assert count(app, ProviderServiceWindow) == 0 and count(app, ProviderInboundMessage) == 0  # nothing else applied
    stopped = evaluate(client, operator, contact, "service_reply")
    assert stopped["decision"] == "deny" and "suppressed" in [r["code"] for r in stopped["reasons"]]


def test_wahook_08_a_disabled_or_no_longer_configured_connection_is_unmapped(
    app: FastAPI, client: TestClient, org: Org
) -> None:  # F154
    configured = app.state.settings

    def deliver(wamid: str) -> int:
        accepted: int = post(client, envelope(change(messages=(message(wamid, sender=STRANGER),)))).json()["accepted"]
        return accepted

    with db(app) as session:
        session.execute(text("UPDATE provider_connections SET enabled = false"))  # revoked
        session.commit()
    assert deliver("wamid.SYNREVOKE001") == 0
    with db(app) as session:
        session.execute(text("UPDATE provider_connections SET enabled = true"))
        session.commit()
    app.state.settings = configured.model_copy(update={"whatsapp_mode": "provider_test"})  # bound in contract_test
    assert deliver("wamid.SYNREVOKE002") == 0
    app.state.settings = configured.model_copy(update={"whatsapp_phone_number_id": "200000000000003"})  # re-pointed
    assert deliver("wamid.SYNREVOKE003") == 0
    app.state.settings = configured
    assert deliver("wamid.SYNREVOKE004") == 1  # the same binding, enabled and configured, is accepted
    with db(app) as session:
        reasons = list(session.scalars(select(ProviderWebhookEnvelope.quarantine_reason).where(
            ProviderWebhookEnvelope.parse_status == "quarantined")))  # fmt: skip
        stored = list(session.scalars(select(ProviderEventItem.provider_message_id)))
    assert reasons == ["webhook_unmapped"] * 3 and stored == ["wamid.SYNREVOKE004"]


def test_wahook_05_a_real_storage_failure_stores_nothing_and_the_retry_is_accepted(
    app: FastAPI, client: TestClient, org: Org
) -> None:  # F155: the real receive path, not a stub
    from sqlalchemy import URL, create_engine, event  # noqa: PLC0415
    from sqlalchemy.orm import Session, sessionmaker  # noqa: PLC0415

    body = envelope(change(messages=(message("wamid.SYN0000000031", sender=STRANGER),)))
    real_factory = app.state.session_factory
    down = create_engine(
        URL.create("postgresql+psycopg", username="nobody", host="127.0.0.1", port=1, database="down_test"),
        connect_args={"connect_timeout": 2},
    )
    try:
        app.state.session_factory = sessionmaker(down)  # Postgres unreachable for the callback
        refused = post(client, body)
        assert refused.status_code == 503 and refused.json()["error"]["code"] == "storage_unavailable"

        def failing_commit() -> Session:  # reachable, but the commit is lost (e.g. the backend is killed)
            session: Session = real_factory()

            def lose(_session: Session) -> None:
                raise OperationalError("COMMIT", {}, Exception("server closed the connection unexpectedly"))

            event.listen(session, "before_commit", lose)
            return session

        app.state.session_factory = failing_commit
        refused = post(client, body)
        assert refused.status_code == 503 and refused.json()["error"]["code"] == "storage_unavailable"
    finally:
        app.state.session_factory = real_factory
        down.dispose()
    assert (
        count(app, ProviderWebhookEnvelope), count(app, ProviderEventItem), count(app, Job, job_type=inbox.JOB_TYPE)
    ) == (0, 0, 0)  # fmt: skip
    accepted = post(client, body)
    assert (accepted.status_code, accepted.json()["accepted"]) == (200, 1)  # Meta's retry once storage is back
    assert (count(app, ProviderWebhookEnvelope), count(app, ProviderEventItem)) == (1, 1)
