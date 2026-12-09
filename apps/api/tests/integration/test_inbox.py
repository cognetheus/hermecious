"""P5.4 acceptance INBOX-01..10 (API + Postgres + the P1.5 runner). Read-only inbox over signed P5.2/P5.3 facts.

Inbound events are signed locally with a test secret (P5.2 path). Test sends go through the real P5.3 confirm path
against the in-process fake Graph layer. Synthetic, zero-filled numbers only; nothing can reach Meta.
"""

import base64
import json
import threading
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select, text

from app.accounts.models import Account
from app.contacts.models import Contact
from app.egress import https_client
from app.inbox import service as inbox
from app.inbox.models import InboxThread
from app.whatsapp import service as connections
from app.whatsapp import test_sends
from app.whatsapp.models import ProviderEventItem
from tests.integration.auth_helpers import db, logged_in, mutation_headers
from tests.integration.test_campaigns import plain_account
from tests.integration.test_eligibility import add_contact
from tests.integration.test_research import Org, worker
from tests.integration.test_whatsapp_test_sends import TEST_DIGITS, TEST_NUMBER, WAMID, FakeGraph, Flow, configure
from tests.integration.test_whatsapp_webhook import (
    KNOWN,
    PHONE,
    STRANGER,
    change,
    drain,
    envelope,
    message,
    post,
    status,
)

pytestmark = pytest.mark.usefixtures("app")
API = "/api/v1/inbox/whatsapp"
CONTENT_KEY = SecretStr("c1:" + "synthetic-inbound-content-key-0123456789")


@pytest.fixture
def org(app: FastAPI) -> Org:
    configure(app, inbound_content_secrets=CONTENT_KEY)
    org = Org(app)
    with db(app) as session:
        connections.bind_connection(session, actor=org.actor, clock=app.state.clock, settings=app.state.settings)
    return org


@pytest.fixture
def owner(app: FastAPI, org: Org) -> tuple[TestClient, str]:
    client = TestClient(app, raise_server_exceptions=False)
    return client, logged_in(client, "owner@r.example")


@pytest.fixture
def operator(client: TestClient, org: Org) -> str:
    return logged_in(client, "operator@r.example")


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    fake = FakeGraph()
    monkeypatch.setattr(test_sends, "CONTRACT_HTTP", lambda _connection: fake)
    return fake


@pytest.fixture
def flow(app: FastAPI, owner: tuple[TestClient, str], client: TestClient, operator: str, graph: FakeGraph) -> Flow:
    return Flow(app, owner, client, operator)


@pytest.fixture
def no_egress(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Any attempt to open a real provider connection is recorded and refused."""
    attempts: list[str] = []

    def refuse(self: Any, method: str, url: str, **_: Any) -> Any:
        attempts.append(f"{method} {url}")
        raise AssertionError("egress attempted")

    monkeypatch.setattr(https_client.PinnedHttpsClient, "request_json", refuse)
    return attempts


def inbound(client: TestClient, wamid: str, sender: str = STRANGER, body: str | None = "hello", **kw: Any) -> Any:
    response = post(client, envelope(change(messages=(message(wamid, sender=sender, text=body, **kw),))))
    assert response.status_code == 200, response.text
    return response


def threads(client: TestClient, **params: Any) -> Any:
    return client.get(f"{API}/threads", params=params)


def only_thread(client: TestClient) -> dict[str, Any]:
    (item,) = threads(client).json()["items"]
    found: dict[str, Any] = item
    return found


def detail(client: TestClient, thread_id: str, **params: Any) -> dict[str, Any]:
    response = client.get(f"{API}/threads/{thread_id}", params=params)
    assert response.status_code == 200, response.text
    found: dict[str, Any] = response.json()
    return found


def snapshot(app: FastAPI, versions: bool = True) -> list[tuple[Any, ...]]:
    with db(app) as session:
        return [
            (t.party_key_id, t.party_digest, t.party_hint, t.last_activity_at, t.last_inbound_seq,
             t.reviewed_through_seq, t.version if versions else None)
            for t in session.scalars(select(InboxThread).order_by(InboxThread.party_digest))
        ]  # fmt: skip


# --- INBOX-01 ------------------------------------------------------------------------------------------------------


def test_inbox_01_verified_inbound_becomes_one_thread_without_enrollment(
    app: FastAPI, client: TestClient, org: Org, operator: str, no_egress: list[str]
) -> None:
    with db(app) as session:
        accounts_before = session.scalar(select(func.count()).select_from(Account))
    inbound(client, "wamid.SYNINBOX0101", body="Assalam o alaikum, fees module ke baare mein batayein")
    drain(app)
    thread = only_thread(client)
    assert thread["party"] == {
        "type": "unmatched", "label": "Unmatched WhatsApp contact", "conflict": None, "address": "+92 ••••••• 555",
        "suppressed": False, "environment": "test",
    }  # fmt: skip
    assert (thread["unread"], thread["reviewed_through_seq"]) == (1, 0)
    (entry,) = detail(client, thread["id"])["entries"]
    assert (entry["type"], entry["provenance"], entry["content"]) == ("inbound", "verified_inbound", "available")
    assert entry["text"] == "Assalam o alaikum, fees module ke baare mein batayein"
    with db(app) as session:  # no lead, contact or account is created from an inbound message
        assert session.scalar(select(func.count()).select_from(Contact)) == 0
        assert session.scalar(select(func.count()).select_from(Account)) == accounts_before
    configure(app, inbound_content_secrets=None)  # without a content key nothing is kept (P5.2 minimization)
    inbound(client, "wamid.SYNINBOX0102", body="second", minutes_ago=1)
    drain(app)
    entries = detail(client, thread["id"])["entries"]
    assert [e["content"] for e in entries] == ["unreadable", "not_retained"]  # no key: nothing can be shown
    assert no_egress == []


# --- INBOX-02 ------------------------------------------------------------------------------------------------------


def test_inbox_02_duplicates_and_racing_first_arrivals_create_one_thread(
    app: FastAPI, client: TestClient, org: Org, operator: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbound(client, "wamid.SYNINBOX0201")
    inbound(client, "wamid.SYNINBOX0201")  # same envelope again
    batch = envelope(change(messages=(message("wamid.SYNINBOX0201", sender=STRANGER),
                                      message("wamid.SYNINBOX0202", sender=STRANGER))))  # fmt: skip
    assert post(client, batch).json()["accepted"] == 1  # different envelope, same provider message id
    outcomes: list[str] = []
    barrier, inside = threading.Barrier(2), threading.Barrier(2)
    real_touch, touched_by = inbox.touch, set[int]()

    def together(*args: Any, **kwargs: Any) -> None:  # both workers are inside the thread upsert at once
        if len(touched_by) < 2:
            touched_by.add(threading.get_ident())
            inside.wait(timeout=20)
        real_touch(*args, **kwargs)

    monkeypatch.setattr(inbox, "touch", together)

    def race(name: str) -> None:
        one_job = worker(app, name)
        one_job.batch = 1  # each worker claims one job, so both are inside processing at once
        barrier.wait(timeout=10)
        outcomes.extend(o.status for o in one_job.run_once())

    workers = [threading.Thread(target=race, args=(f"worker-{i}",)) for i in range(2)]
    for t in workers:
        t.start()
    for t in workers:
        t.join(timeout=60)
    assert len(touched_by) == 2 and not inside.broken  # two workers really raced on the first contact
    monkeypatch.setattr(inbox, "touch", real_touch)
    drain(app)
    thread = only_thread(client)
    assert thread["unread"] == 2 and len(detail(client, thread["id"])["entries"]) == 2
    inbound(client, "wamid.SYNINBOX0202")  # redelivery after processing
    drain(app)
    assert only_thread(client)["unread"] == 2


# --- INBOX-03 / INBOX-08 -------------------------------------------------------------------------------------------


def test_inbox_03_08_test_send_statuses_reconcile_and_are_never_a_prospect(
    app: FastAPI, client: TestClient, org: Org, flow: Flow, graph: FakeGraph
) -> None:
    recipient, template = flow.ready()
    post(client, envelope(change(statuses=(status(WAMID, "delivered", 0.4),))))  # before Graph answered
    drain(app)
    created = flow.preview(recipient, template).json()
    assert flow.confirm(created).json()["state"] == "provider_accepted"
    for state, minutes in (("read", 0.2), ("sent", 0.5), ("failed", 0.1)):  # out of order, then a contradiction
        post(client, envelope(change(statuses=(status(WAMID, state, minutes),))))
        drain(app)
    app.state.clock.advance(timedelta(seconds=1))  # distinct confirmation times keep the order deterministic
    second = flow.preview(recipient, template, ["Again"]).json()
    graph.sends.append((200, FakeGraph.accepted("wamid.SYNTESTSEND000000009")))
    flow.confirm(second)  # accepted, no webhook ever arrives
    inbound(client, "wamid.SYNINBOX0301", sender=TEST_DIGITS, body="Received, thanks", minutes_ago=-0.5)
    drain(app)
    thread = only_thread(client)
    assert thread["party"]["type"] == "test_recipient" and thread["party"]["label"].startswith("TEST recipient")
    entries = detail(client, thread["id"])["entries"]
    assert [e["type"] for e in entries] == ["test_outbound", "test_outbound", "inbound"]
    first, unknown, reply = entries
    assert first["provenance"] == "provider_test" and first["delivery"] == {
        "status": "read", "conflict": "failed_after_delivered",
    }  # fmt: skip
    assert [s["status"] for s in first["statuses"]] == ["sent", "delivered", "read", "failed"]  # provider order
    assert unknown["delivery"] == {"status": "accepted_unknown_delivery", "conflict": None} and not unknown["statuses"]
    assert reply["text"] == "Received, thanks"
    # A registered test phone can never be mapped to a school prospect: creating such a contact is refused.
    school = plain_account(app, org, "Test Number Collision School (Synthetic)")
    refused = add_contact(client, flow.operator, school, TEST_NUMBER)
    assert refused.status_code == 409 and "test recipient" in refused.json()["error"]["message"]
    party = only_thread(client)["party"]
    assert (party["type"], party["conflict"]) == ("test_recipient", None)
    # Once the recipient is revoked the number may become a sourced contact, but the thread stays the TEST
    # recipient's history and is flagged, never relabelled as a prospect (audit F173).
    owner_client, csrf = flow.owner
    revoked = owner_client.post(
        f"/api/v1/integrations/whatsapp/test-recipients/{recipient}/revoke", headers=mutation_headers(csrf)
    )
    assert revoked.status_code == 200, revoked.text
    assert add_contact(client, flow.operator, school, TEST_NUMBER).status_code == 201
    party = only_thread(client)["party"]
    assert (party["type"], party["conflict"]) == ("test_recipient", "matches_sourced_contact")


# --- INBOX-04 ------------------------------------------------------------------------------------------------------


def test_inbox_04_crash_rollback_and_repeated_rebuild_keep_the_same_timeline(
    app: FastAPI, client: TestClient, org: Org, owner: tuple[TestClient, str], operator: str, no_egress: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip

    for n, sender in enumerate((STRANGER, KNOWN, STRANGER)):
        inbound(client, f"wamid.SYNINBOX040{n}", sender=sender, body=f"message {n}", minutes_ago=3 - n)
    real_touch = inbox.touch

    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("worker killed mid-transaction")

    monkeypatch.setattr(inbox, "touch", crash)
    drain(app)  # every item fails inside its transaction: nothing half-applied
    with db(app) as session:
        assert session.scalar(select(func.count()).select_from(InboxThread)) == 0
    monkeypatch.setattr(inbox, "touch", real_touch)
    owner_client, csrf = owner  # the supported replay: the owner re-queues the parked items
    requeue = owner_client.post("/api/v1/integrations/whatsapp/inbox/requeue", headers=mutation_headers(csrf))
    assert requeue.json() == {"requeued": 3}
    post(client, envelope(change(messages=(message("wamid.SYNINBOX0409", sender=STRANGER),))))  # wakes the runner
    drain(app)
    before, snapshot_without_versions = snapshot(app), snapshot(app, versions=False)
    timelines = {t["id"]: detail(client, t["id"])["entries"] for t in threads(client).json()["items"]}
    assert len(before) == 2 and sum(len(e) for e in timelines.values()) == 4
    owner_client, csrf = owner
    for _ in range(2):  # rebuild twice: identical rows and versions
        assert owner_client.post(f"{API}/rebuild", headers=mutation_headers(csrf)).status_code == 202
        app.state.clock.advance(timedelta(seconds=1))
        drain(app)
        assert snapshot(app) == before
    with db(app) as session:  # a rebuild that is rolled back changes nothing
        connection_id = session.scalar(select(InboxThread.provider_connection_id).limit(1))
        assert connection_id is not None
        inbox.rebuild(session, org.id, connection_id, app.state.clock.now())
        session.rollback()
        session.execute(text("DELETE FROM inbox_threads"))  # the projection is lost entirely
        session.commit()
    assert owner_client.post(f"{API}/rebuild", headers=mutation_headers(csrf)).status_code == 202
    drain(app)
    assert snapshot(app, versions=False) == snapshot_without_versions
    rebuilt = {t["party"]["address"]: detail(client, t["id"])["entries"] for t in threads(client).json()["items"]}
    assert sorted(rebuilt.values(), key=len) == sorted(timelines.values(), key=len)
    assert no_egress == []


# --- INBOX-05 ------------------------------------------------------------------------------------------------------


def test_inbox_05_other_tenants_roles_and_sessions_cannot_read_or_mutate(
    app: FastAPI, client: TestClient, org: Org, operator: str
) -> None:
    inbound(client, "wamid.SYNINBOX0501")
    post(client, envelope(change(messages=(message("wamid.SYNINBOX0502"),)), waba="100000000000999"))  # wrong WABA
    post(client, envelope(change(messages=(message("wamid.SYNINBOX0503"),), phone="200000000000999")))  # unbound
    drain(app)
    thread = only_thread(client)
    other = Org(app, "Other Org", prefix="s")
    stranger = TestClient(app, raise_server_exceptions=False)
    csrf = logged_in(stranger, "owner@s.example")
    assert threads(stranger).json()["items"] == []
    assert stranger.get(f"{API}/threads/{thread['id']}").status_code == 404
    review = {"through_seq": thread["last_inbound_seq"]}
    assert stranger.post(f"{API}/threads/{thread['id']}/review", json=review,
                         headers=mutation_headers(csrf)).status_code == 404  # fmt: skip
    assert stranger.post(f"{API}/rebuild", headers=mutation_headers(csrf)).status_code == 404  # no connection
    assert other.id != org.id
    observer = TestClient(app, raise_server_exceptions=False)
    observer_csrf = logged_in(observer, "observer@r.example")
    assert threads(observer).status_code == 403 and observer.get(f"{API}/threads/{thread['id']}").status_code == 403
    assert observer.post(f"{API}/threads/{thread['id']}/review", json=review,
                         headers=mutation_headers(observer_csrf)).status_code == 403  # fmt: skip
    assert client.post(f"{API}/rebuild", headers=mutation_headers(operator)).status_code == 403  # owner only
    assert client.post(f"{API}/threads/{thread['id']}/review", json=review).status_code == 403  # no CSRF
    with db(app) as session:
        session.execute(text("UPDATE auth_sessions SET revoked_at = now()"))
        session.commit()
    assert threads(client).status_code == 401
    with db(app) as session:
        assert session.scalar(select(InboxThread.reviewed_through_seq)) == 0  # nothing was mutated


# --- INBOX-06 ------------------------------------------------------------------------------------------------------


def test_inbox_06_numbers_secrets_and_markup_are_never_exposed(
    app: FastAPI, client: TestClient, org: Org, operator: str, json_logs: Any
) -> None:
    hostile = '<script>alert("x")</script><img src=x onerror=alert(1)> call +923001234567 ' + "\ud800"
    inbound(client, "wamid.SYNINBOX0601", body=hostile)
    inbound(client, "wamid.SYNINBOX0602", body="روکیں نہیں، تفصیلات بھیجیں", minutes_ago=1)
    drain(app)
    thread = only_thread(client)
    response = client.get(f"{API}/threads/{thread['id']}")
    assert response.headers["cache-control"] == "private, no-store"
    first, urdu = response.json()["entries"]
    assert first["text"] == hostile.replace("\ud800", "�")  # returned as data, never rendered here
    assert urdu["text"] == "روکیں نہیں، تفصیلات بھیجیں"
    raw = response.text + threads(client).text
    assert STRANGER not in raw and f"+{STRANGER}" not in raw  # the sender number never leaves the server
    logged = json.dumps(json_logs(), default=str)
    assert "onerror" not in logged and STRANGER not in logged and "تفصیلات" not in logged
    with db(app) as session:
        stored = json.dumps([i.normalized_json for i in session.scalars(select(ProviderEventItem))], ensure_ascii=False)
        assert "onerror" not in stored and "تفصیلات" not in stored and STRANGER not in stored  # sealed only
        item = session.scalar(
            select(ProviderEventItem).where(ProviderEventItem.provider_message_id == "wamid.SYNINBOX0601")
        )
        assert item is not None
        sealed = dict(item.normalized_json["sealed_text"])
        ct = bytearray(base64.b64decode(sealed["ct"]))
        ct[0] ^= 1
        item.normalized_json = item.normalized_json | {"sealed_text": sealed | {"ct": base64.b64encode(ct).decode()}}
        moved = session.scalar(
            select(ProviderEventItem).where(ProviderEventItem.provider_message_id == "wamid.SYNINBOX0602")
        )
        assert moved is not None
        moved.normalized_json = moved.normalized_json | {"sealed_text": sealed}  # ciphertext moved to another message
        session.commit()
    assert [e["content"] for e in detail(client, thread["id"])["entries"]] == ["unreadable", "unreadable"]
    app.state.clock.advance(timedelta(days=91))
    client.cookies.clear()
    logged_in(client, "operator@r.example")
    assert [e["content"] for e in detail(client, thread["id"])["entries"]] == ["expired", "expired"]
    inbound(client, "wamid.SYNINBOX0603", body="new", minutes_ago=-(91 * 24 * 60) + 1)  # "now" on the moved clock
    drain(app)  # the processor purges sealed text past retention
    with db(app) as session:
        kept = [i.provider_message_id for i in session.scalars(select(ProviderEventItem))
                if "sealed_text" in i.normalized_json]  # fmt: skip
    assert kept == ["wamid.SYNINBOX0603"]


def test_inbox_06_an_empty_or_non_string_text_payload_is_labelled_empty_not_not_retained(
    app: FastAPI, client: TestClient, org: Org, operator: str
) -> None:
    inbound(client, "wamid.SYNINBOX0611", body="", minutes_ago=3)  # a content key IS configured
    inbound(client, "wamid.SYNINBOX0612", body=None, minutes_ago=2)
    numeric = message("wamid.SYNINBOX0613", sender=STRANGER, minutes_ago=1)
    numeric["text"] = {"body": 12345}
    assert post(client, envelope(change(messages=(numeric,)))).json()["accepted"] == 1
    inbound(client, "wamid.SYNINBOX0614", body="real text", minutes_ago=0.5)
    drain(app)
    entries = detail(client, only_thread(client)["id"])["entries"]
    assert [(e["content"], e["text"]) for e in entries] == [
        ("empty", None), ("empty", None), ("empty", None), ("available", "real text"),
    ]  # fmt: skip


# --- INBOX-07 ------------------------------------------------------------------------------------------------------


def test_inbox_07_stable_pagination_ties_and_late_arrivals(
    app: FastAPI, client: TestClient, org: Org, operator: str
) -> None:
    senders = [f"92000000060{n}" for n in range(7)]
    for n, sender in enumerate(senders):  # identical provider timestamps on purpose
        inbound(client, f"wamid.SYNINBOX07{n:02}", sender=sender, minutes_ago=2)
    drain(app)
    seen: list[str] = []
    cursor = None
    while True:
        page = threads(client, limit=3, **({"cursor": cursor} if cursor else {})).json()
        seen += [t["id"] for t in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == 7 and len(set(seen)) == 7
    assert [t["id"] for t in threads(client, limit=50).json()["items"]] == seen  # same order as the paged walk
    for n in range(5):  # one party, identical timestamps, then page the timeline backwards
        inbound(client, f"wamid.SYNINBOX07T{n}", sender=senders[0], minutes_ago=1)
    drain(app)
    target = next(t for t in threads(client).json()["items"] if t["party"]["address"].endswith("600"))
    newest = detail(client, target["id"], limit=4)
    older = detail(client, target["id"], limit=4, before=newest["before_cursor"])
    ids = [e["id"] for e in older["entries"] + newest["entries"]]
    assert len(ids) == 6 and len(set(ids)) == 6 and older["before_cursor"] is None
    review = {"through_seq": newest["thread"]["last_inbound_seq"]}
    assert client.post(f"{API}/threads/{target['id']}/review", json=review,
                       headers=mutation_headers(operator)).json()["changed"]  # fmt: skip
    inbound(client, "wamid.SYNINBOX07LATE", sender=senders[0], minutes_ago=60)  # backdated, arrives late
    drain(app)
    late = detail(client, target["id"], limit=100)
    assert late["thread"]["unread"] == 1 and late["entries"][0]["id"] != ids[0]  # placed by provider time, unread
    assert threads(client, cursor="not-a-cursor").status_code == 422
    assert threads(client, limit=500).status_code == 422
    assert client.get(f"{API}/threads/{target['id']}", params={"limit": 101}).status_code == 422


# --- INBOX-09 ------------------------------------------------------------------------------------------------------


def test_inbox_09_mark_reviewed_is_local_audited_idempotent_and_race_safe(
    app: FastAPI, client: TestClient, org: Org, operator: str, no_egress: list[str]
) -> None:
    inbound(client, "wamid.SYNINBOX0901")
    inbound(client, "wamid.SYNINBOX0902", minutes_ago=1)
    drain(app)
    thread = only_thread(client)
    url = f"{API}/threads/{thread['id']}/review"
    statuses: list[Any] = []
    barrier = threading.Barrier(2)

    def race() -> None:
        local = TestClient(app, raise_server_exceptions=False)
        csrf = logged_in(local, "operator@r.example")
        barrier.wait(timeout=10)
        statuses.append(local.post(url, json={"through_seq": thread["last_inbound_seq"]},
                                   headers=mutation_headers(csrf)).json())  # fmt: skip

    racers = [threading.Thread(target=race) for _ in range(2)]
    for t in racers:
        t.start()
    for t in racers:
        t.join(timeout=30)
    assert sorted(s["changed"] for s in statuses) == [False, True]
    again = client.post(url, json={"through_seq": 1}, headers=mutation_headers(operator)).json()
    assert again["changed"] is False and again["reviewed_through_seq"] == thread["last_inbound_seq"]
    beyond = client.post(url, json={"through_seq": 10**12}, headers=mutation_headers(operator)).json()
    assert beyond["changed"] is False  # clamped to what exists
    assert (
        client.post(url, json={"through_seq": 1, "send": True}, headers=mutation_headers(operator)).status_code == 422
    )
    with db(app) as session:
        audits = session.scalar(text("SELECT count(*) FROM action_audits WHERE action_type = 'inbox.thread_reviewed'"))
    assert audits == 1
    assert only_thread(client)["unread"] == 0
    inbound(client, "wamid.SYNINBOX0903", minutes_ago=0.5)
    drain(app)
    assert only_thread(client)["unread"] == 1
    assert no_egress == []


# --- INBOX-10 (API part; the browser part is e2e/inbox.spec.ts) ----------------------------------------------------


def test_inbox_10_no_reply_send_or_enrollment_surface_exists(app: FastAPI, client: TestClient, org: Org) -> None:
    from fastapi.routing import iter_route_contexts  # noqa: PLC0415

    from app.jobs import registry  # noqa: PLC0415

    paths = {(m, str(c.path)) for c in iter_route_contexts(app.routes) for m in (c.methods or ())}
    inbox_routes = sorted(p for p in paths if p[1].startswith(API))
    assert inbox_routes == sorted([
        ("GET", f"{API}/threads"), ("GET", f"{API}/threads/{{thread_id}}"), ("POST", f"{API}/intent/backfill"),
        ("POST", f"{API}/messages/{{message_id}}/intent-review"), ("POST", f"{API}/rebuild"),
        ("POST", f"{API}/threads/{{thread_id}}/review"),  # P6.1 adds two local, non-sending routes
        ("GET", f"{API}/messages/{{message_id}}/reply-proposals"),  # P6.2: drafts for review, never sent
        ("POST", f"{API}/messages/{{message_id}}/reply-proposals"),
        ("POST", f"{API}/messages/{{message_id}}/reply-proposals/{{proposal_id}}/reject"),
        ("GET", f"{API}/threads/{{thread_id}}/ownership"),  # P6.3: human ownership and handoff; nothing sends
        ("POST", f"{API}/threads/{{thread_id}}/ownership"), ("GET", f"{API}/handoffs"), ("GET", f"{API}/assignees"),
        # ADR-035 (P6.5): a simulated reply approval and the auto-reply control; simulation only, cannot reach Meta
        ("POST", f"{API}/messages/{{message_id}}/reply-proposals/{{proposal_id}}/approve"),
        ("GET", f"{API}/auto-replies"), ("POST", f"{API}/auto-replies"),
    ])  # fmt: skip
    # ADR-035: simulation-only, max_attempts=1, dev/test only; see test_auto_reply_policy
    assert {t for t, _v in registry.REGISTRY if any(w in t for w in ("send", "reply", "dispatch"))} == {
        "conversation.auto_reply"
    }
    assert PHONE  # the bound test phone; the inbox has no route that takes a number


def test_inbox_05_two_tenants_with_the_same_sender_digest_and_message_id_never_collide(
    app: FastAPI, client: TestClient, org: Org, operator: str
) -> None:
    inbound(client, "wamid.SYNSHARED0001", body="from the first tenant")
    other = Org(app, "Second Tenant", prefix="s")
    configure(app, inbound_content_secrets=CONTENT_KEY, whatsapp_phone_number_id="200000000000003")
    with db(app) as session:
        connections.bind_connection(session, actor=other.actor, clock=app.state.clock, settings=app.state.settings)
    body = envelope(change(messages=(message("wamid.SYNSHARED0001", sender=STRANGER, text="from the second"),),
                           phone="200000000000003"))  # fmt: skip
    assert post(client, body).json()["accepted"] == 1  # same wamid and sender, another connection
    drain(app)
    with db(app) as session:
        rows = session.execute(text("SELECT organization_id, party_digest FROM inbox_threads")).all()
    assert len(rows) == 2 and rows[0].party_digest == rows[1].party_digest and rows[0][0] != rows[1][0]
    (mine,) = threads(client).json()["items"]
    assert [e["text"] for e in detail(client, mine["id"])["entries"]] == ["from the first tenant"]
    theirs = TestClient(app, raise_server_exceptions=False)
    logged_in(theirs, "operator@s.example")
    (second,) = threads(theirs).json()["items"]
    assert [e["text"] for e in detail(theirs, second["id"])["entries"]] == ["from the second"]
    assert theirs.get(f"{API}/threads/{mine['id']}").status_code == 404


# --- audit group G14 -----------------------------------------------------------------------------------------------


def crash(*args: Any, **kwargs: Any) -> None:
    raise RuntimeError("worker killed mid-transaction")


def requeue(owner: tuple[TestClient, str]) -> dict[str, Any]:
    owner_client, csrf = owner
    found: dict[str, Any] = owner_client.post("/api/v1/integrations/whatsapp/inbox/requeue",
                                              headers=mutation_headers(csrf)).json()  # fmt: skip
    return found


def test_inbox_09_a_message_projected_after_a_review_is_unread_even_if_it_arrived_first(
    app: FastAPI, client: TestClient, org: Org, owner: tuple[TestClient, str], operator: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    inbound(client, "wamid.SYNINBOXLATEA", body="first", minutes_ago=2)  # A arrives first ...
    real_touch = inbox.touch
    monkeypatch.setattr(inbox, "touch", crash)
    drain(app)  # ... and is parked as failed
    monkeypatch.setattr(inbox, "touch", real_touch)
    inbound(client, "wamid.SYNINBOXLATEB", body="second", minutes_ago=1)  # B arrives later and is projected
    drain(app)
    thread = only_thread(client)
    assert thread["unread"] == 1
    stale_review = {"through_seq": thread["last_inbound_seq"]}  # what the operator's page shows right now
    url = f"{API}/threads/{thread['id']}/review"
    assert client.post(url, json=stale_review, headers=mutation_headers(operator)).json()["changed"] is True
    assert requeue(owner) == {"requeued": 1}
    inbound(client, "wamid.SYNINBOXWAKE", sender=KNOWN)  # another party: wakes the runner
    drain(app)
    target = next(t for t in threads(client).json()["items"] if t["id"] == thread["id"])
    assert target["unread"] == 1  # A was projected after the review: it is unread, never hidden
    late = detail(client, thread["id"])
    first = next(e for e in late["entries"] if e["text"] == "first")
    second = next(e for e in late["entries"] if e["text"] == "second")
    assert first["seq"] > late["thread"]["reviewed_through_seq"] >= second["seq"]
    replay = client.post(url, json=stale_review, headers=mutation_headers(operator)).json()  # a page loaded earlier
    assert replay["changed"] is False and detail(client, thread["id"])["thread"]["unread"] == 1


class Killed(BaseException):
    """The process dies: not an exception the processor could catch and park."""


def test_inbox_04_a_killed_worker_mid_item_is_reclaimed_with_the_same_timeline(
    app: FastAPI, client: TestClient, org: Org, operator: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.jobs import registry, runner  # noqa: PLC0415

    for n in range(3):
        inbound(client, f"wamid.SYNINBOXKILL{n}", body=f"message {n}", minutes_ago=3 - n)
    clock = app.state.clock
    with db(app) as session:
        [claimed] = runner.claim_due_jobs(session, worker_id="doomed", max_items=1, now=clock.now())
    assert claimed.job_type == "provider_inbox.process"
    real_touch, calls = inbox.touch, []

    def dies_on_the_second_item(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) == 2:
            raise Killed
        real_touch(*args, **kwargs)

    monkeypatch.setattr(inbox, "touch", dies_on_the_second_item)
    with db(app) as session, pytest.raises(Killed):  # item 1 is committed; the worker dies inside item 2
        spec = registry.resolve(claimed.job_type, 1, "test")
        spec.handler(session, registry.JobContext(claimed.id, claimed.organization_id, 1, clock.now()),
                     spec.payload_model.model_validate(claimed.payload))  # fmt: skip
    monkeypatch.setattr(inbox, "touch", real_touch)
    drain(app)  # the other queued jobs run; the dead worker's job is still leased
    with db(app) as session:
        assert session.scalar(text("SELECT status FROM jobs WHERE id = :i"), {"i": claimed.id}) == "running"
    clock.advance(runner.LEASE + timedelta(seconds=1))  # the lease expires: a fresh worker reclaims the job
    client.cookies.clear()
    logged_in(client, "operator@r.example")
    drain(app)
    with db(app) as session:
        assert session.scalar(text("SELECT status FROM jobs WHERE id = :i"), {"i": claimed.id}) == "succeeded"
    thread = only_thread(client)
    entries = detail(client, thread["id"])["entries"]
    assert [e["text"] for e in entries] == ["message 0", "message 1", "message 2"]
    assert sorted(e["seq"] for e in entries) == [1, 2, 3] and thread["unread"] == 3


def test_inbox_04_rebuild_restores_outbound_test_sends_and_their_statuses(
    app: FastAPI, client: TestClient, org: Org, owner: tuple[TestClient, str], flow: Flow, graph: FakeGraph
) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()
    assert flow.confirm(created).json()["state"] == "provider_accepted"
    for state, minutes in (("sent", 0.4), ("delivered", 0.3)):
        post(client, envelope(change(statuses=(status(WAMID, state, minutes),))))
        drain(app)
    app.state.clock.advance(timedelta(seconds=1))
    second = flow.preview(recipient, template, ["Again"]).json()
    graph.sends.append((200, FakeGraph.accepted("wamid.SYNTESTSEND000000009")))
    assert flow.confirm(second).json()["state"] == "provider_accepted"
    inbound(client, "wamid.SYNINBOX04R1", sender=TEST_DIGITS, body="Got it", minutes_ago=-0.5)
    drain(app)
    before = snapshot(app, versions=False)
    (thread,) = threads(client).json()["items"]
    timeline = detail(client, thread["id"])["entries"]
    assert [e["type"] for e in timeline] == ["test_outbound", "test_outbound", "inbound"]
    assert timeline[0]["delivery"]["status"] == "delivered" and len(timeline[0]["statuses"]) == 2
    owner_client, csrf = owner
    with db(app) as session:
        session.execute(text("DELETE FROM conversation_owners"))
        session.execute(text("DELETE FROM inbox_threads"))  # the projection is lost entirely
        session.commit()
    for _ in range(2):  # rebuild twice from the sources: the same thread and the same timeline
        assert owner_client.post(f"{API}/rebuild", headers=mutation_headers(csrf)).status_code == 202
        app.state.clock.advance(timedelta(seconds=1))
        drain(app)
        assert snapshot(app, versions=False) == before
    (rebuilt,) = threads(client).json()["items"]
    assert detail(client, rebuilt["id"])["entries"] == timeline


def test_inbox_07_crafted_cursors_are_rejected_not_crashed(
    app: FastAPI, client: TestClient, org: Org, operator: str
) -> None:
    inbound(client, "wamid.SYNINBOXCUR1")
    drain(app)
    thread = only_thread(client)
    crafted = [
        ["2026-01-01T00:00:00+00:00", 5],
        ["2026-01-01T00:00:00+00:00", None],
        [5, "x"],
        ["2026-01-01T00:00:00+00:00", "00000000-0000-0000-0000-000000000000", "extra"],
        {"at": "2026-01-01T00:00:00+00:00"},
        "2026-01-01T00:00:00+00:00",
        None,
    ]
    for value in crafted:
        cursor = base64.urlsafe_b64encode(json.dumps(value).encode()).decode()
        assert threads(client, cursor=cursor).status_code == 422, value
        assert client.get(f"{API}/threads/{thread['id']}", params={"before": cursor}).status_code == 422, value
    not_utf8 = base64.urlsafe_b64encode(b"\xff\xfe[").decode()
    assert threads(client, cursor=not_utf8).status_code == 422


def test_inbox_05_a_review_can_never_name_a_user_of_another_organization(
    app: FastAPI, client: TestClient, org: Org
) -> None:
    from sqlalchemy.exc import IntegrityError  # noqa: PLC0415

    inbound(client, "wamid.SYNINBOXORG1")
    drain(app)
    other = Org(app, "Other Org", prefix="s")
    with db(app) as session, pytest.raises(IntegrityError):
        session.execute(text("UPDATE inbox_threads SET reviewed_by = :u"), {"u": other.owner})
        session.commit()
    with db(app) as session:  # a user of the same organization is accepted
        session.execute(text("UPDATE inbox_threads SET reviewed_by = :u"), {"u": org.owner})
        session.commit()
