"""P5.3 acceptance WATEST-01..09 (API + Postgres; a local fake Graph layer injected in contract_test mode).

WATEST-10 (a real message to a real test phone) needs Meta credentials and owner approval: BLOCKED_EXTERNAL.
Synthetic, zero-filled numbers only; no request leaves the process.
"""

import json
import threading
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select, text

from app.contacts import addresses
from app.contacts import service as contacts_service
from app.contacts.models import Contact
from app.egress.https_client import UpstreamUncertain
from app.whatsapp import service, test_sends
from app.whatsapp.contracts import ProviderConnectionView
from app.whatsapp.models import ProviderTestSend
from tests.integration.auth_helpers import db, logged_in, mutation_headers
from tests.integration.test_campaigns import plain_account
from tests.integration.test_eligibility import add_contact
from tests.integration.test_research import Org
from tests.integration.test_whatsapp_webhook import PHONE, SECRET, WABA, change, drain, envelope, message, post, status

pytestmark = pytest.mark.usefixtures("app")
FIXTURES = Path(__file__).parents[1] / "fixtures" / "whatsapp"
API = "/api/v1/integrations/whatsapp"
TEST_NUMBER, TEST_DIGITS = "+920000000201", "920000000201"
WAMID = "wamid.SYNTESTSEND000000001"


class FakeGraph:
    """Serves the template pages and scripted `/messages` replies; records every call. No socket is opened."""

    def __init__(self) -> None:
        self.pages = [
            (FIXTURES / "templates_approved_page.json").read_bytes(),
            (FIXTURES / "templates_paused_page.json").read_bytes(),
        ]
        self.sends: list[tuple[int, bytes] | Exception] = []
        self.calls: list[dict[str, Any]] = []
        self.template_override: dict[str, Any] | None = None
        self.catalog_error: tuple[int, bytes] | None = None
        self.during_catalog: Any = None  # runs inside the template GET (e.g. a commit from another session)

    def request_json(
        self, method: str, url: str, *, body: Any = None, query: Any = None, bearer: str | None = None
    ) -> tuple[int, bytes]:
        self.calls.append({"method": method, "url": url, "body": body, "query": dict(query or {})})
        if method == "GET" and url.endswith("/message_templates"):
            if self.during_catalog is not None:
                self.during_catalog()
            if self.catalog_error is not None:
                return self.catalog_error
            if self.template_override is not None:
                return 200, json.dumps({"data": [self.template_override]}).encode()
            return 200, self.pages[1 if (query or {}).get("after") == "QVFIUPAGE2" else 0]
        reply = self.sends.pop(0) if self.sends else (200, self.accepted())
        if isinstance(reply, Exception):
            raise reply
        return reply

    @staticmethod
    def accepted(wamid: str = WAMID) -> bytes:
        return json.dumps({"messaging_product": "whatsapp", "contacts": [{"input": TEST_DIGITS, "wa_id": TEST_DIGITS}],
                           "messages": [{"id": wamid, "message_status": "accepted"}]}).encode()  # fmt: skip

    def posts(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["method"] == "POST"]


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    fake = FakeGraph()

    def http(_connection: ProviderConnectionView) -> FakeGraph:
        return fake

    monkeypatch.setattr(test_sends, "CONTRACT_HTTP", http)
    return fake


def configure(app: FastAPI, **over: Any) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={
            "whatsapp_mode": "contract_test", "whatsapp_waba_id": WABA, "whatsapp_phone_number_id": PHONE,
            "whatsapp_app_secret": SecretStr(SECRET), "whatsapp_test_recipients": SecretStr(TEST_NUMBER),
            "whatsapp_test_outbound_enabled": True, **over,
        }
    )  # fmt: skip


@pytest.fixture
def org(app: FastAPI) -> Org:
    configure(app)
    org = Org(app)
    with db(app) as session:
        service.bind_connection(session, actor=org.actor, clock=app.state.clock, settings=app.state.settings)
    return org


@pytest.fixture
def owner(app: FastAPI, org: Org) -> tuple[TestClient, str]:
    client = TestClient(app, raise_server_exceptions=False)
    return client, logged_in(client, "owner@r.example")


@pytest.fixture
def operator(client: TestClient, org: Org) -> str:
    return logged_in(client, "operator@r.example")


class Flow:
    def __init__(self, app: FastAPI, owner: tuple[TestClient, str], client: TestClient, operator: str) -> None:
        self.app, self.owner, self.client, self.operator = app, owner, client, operator

    def sync(self) -> Any:
        return self.owner[0].post(f"{API}/templates/sync", headers=mutation_headers(self.owner[1]))

    def template(self, name: str = "hermecious_test_ping") -> str:
        items = self.client.get(f"{API}/templates").json()["items"]
        found: str = next(t["id"] for t in items if t["name"] == name)
        return found

    def register(self, address: str = TEST_NUMBER) -> Any:
        body = {"address": address, "label": "Owner's own phone",
                "consent_statement": "I own this number and agree to receive Hermecious test templates."}  # fmt: skip
        return self.owner[0].post(f"{API}/test-recipients", json=body, headers=mutation_headers(self.owner[1]))

    def preview(
        self, recipient: str, template: str, params: list[str] | None = None, extra: dict[str, str] | None = None
    ) -> Any:
        body = {"recipient_id": recipient, "template_id": template, "parameters": params or ["Owner"],
                "idempotency_key": f"preview-{uuid.uuid4().hex}", **(extra or {})}  # fmt: skip
        return self.client.post(f"{API}/test-sends", json=body, headers=mutation_headers(self.operator))

    def confirm(self, created: dict[str, Any], who: tuple[TestClient, str] | None = None, **over: Any) -> Any:
        client, csrf = who or self.owner
        body = {"preview_digest": created["preview_digest"], "confirmation_nonce": created["confirmation_nonce"]}
        body |= over
        return client.post(f"{API}/test-sends/{created['id']}/confirm", json=body, headers=mutation_headers(csrf))

    def ready(self) -> tuple[str, str]:
        assert self.sync().status_code == 200
        recipient = self.register()
        assert recipient.status_code == 201, recipient.text
        return recipient.json()["id"], self.template()


@pytest.fixture
def flow(app: FastAPI, owner: tuple[TestClient, str], client: TestClient, operator: str, graph: FakeGraph) -> Flow:
    return Flow(app, owner, client, operator)


def sends(app: FastAPI) -> int:
    with db(app) as session:
        return int(session.scalar(select(func.count()).select_from(ProviderTestSend)) or 0)


# --- WATEST-01 -----------------------------------------------------------------------------------------------------


def test_watest_01_owner_confirmed_single_recipient_template(
    app: FastAPI, client: TestClient, flow: Flow, graph: FakeGraph
) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template)
    assert created.status_code == 201, created.text
    preview = created.json()
    assert preview["state"] == "awaiting_confirmation" and preview["label"] == test_sends.CONFIRM_LABEL
    assert preview["preview_text"] == "Hello Owner, this is a Hermecious test message."
    assert (preview["recipient"], preview["template"]["category"]) == ("+92 ••••••• 201", "UTILITY")
    assert graph.posts() == []  # a preview never sends
    assert flow.confirm(preview, who=(client, flow.operator)).status_code == 403  # owners only
    confirmed = flow.confirm(preview)
    assert confirmed.status_code == 200, confirmed.text
    assert (confirmed.json()["state"], confirmed.json()["provider_message_id"]) == ("provider_accepted", WAMID)
    (call,) = graph.posts()
    assert call["url"] == f"https://graph.facebook.com/v26.0/{PHONE}/messages"
    assert call["body"]["to"] == TEST_DIGITS and call["body"]["template"]["name"] == "hermecious_test_ping"
    assert call["body"]["template"]["components"][0]["parameters"] == [{"type": "text", "text": "Owner"}]
    observer = TestClient(app, raise_server_exceptions=False)
    logged_in(observer, "observer@r.example")
    seen = observer.get(f"{API}/test-sends/{preview['id']}").json()
    assert set(seen) == {"id", "state", "delivery", "created_at", "real_message", "label"}  # redacted


# --- WATEST-02 -----------------------------------------------------------------------------------------------------


def test_watest_02_only_a_current_approved_supported_template_is_usable(
    app: FastAPI, flow: Flow, graph: FakeGraph
) -> None:
    recipient, template = flow.ready()
    items = {t["name"]: t for t in flow.client.get(f"{API}/templates").json()["items"]}
    assert set(items) == {"hermecious_test_ping", "promo_paused", "otp_code", "media_header"}  # both pages
    assert [c["query"].get("after") for c in graph.calls if c["method"] == "GET"] == [None, "QVFIUPAGE2"]
    assert (items["promo_paused"]["provider_status"], items["promo_paused"]["usable_for_test"]) == ("PAUSED", False)
    assert items["otp_code"]["usable_for_test"] is False and items["media_header"]["supported"] is False
    for name, reason in (("promo_paused", "not_approved"), ("otp_code", "category_not_allowed"),
                         ("media_header", "unsupported_components")):  # fmt: skip
        refused = flow.preview(recipient, items[name]["id"], [] if name != "otp_code" else ["1"])
        assert refused.status_code == 409 and reason in refused.json()["error"]["message"], name
    created = flow.preview(recipient, template).json()
    graph.template_override = {
        "id": "900000000000001", "name": "hermecious_test_ping", "language": "en_US", "category": "UTILITY",
        "status": "APPROVED", "components": [{"type": "BODY", "text": "Changed wording {{1}}."}],
    }  # fmt: skip
    changed = flow.confirm(created)
    assert changed.status_code == 409 and "template_changed" in changed.json()["error"]["message"]
    graph.template_override = None
    app.state.clock.advance(timedelta(minutes=16))
    flow.client.cookies.clear()
    flow.operator = logged_in(flow.client, "operator@r.example")
    stale = flow.preview(recipient, template, ["Later"])
    assert stale.status_code == 409 and "stale_catalog" in stale.json()["error"]["message"]
    assert graph.posts() == []


# --- WATEST-03 -----------------------------------------------------------------------------------------------------


def test_watest_03_sourced_or_forged_numbers_are_refused_server_side(
    app: FastAPI, client: TestClient, org: Org, flow: Flow, graph: FakeGraph
) -> None:
    assert flow.sync().status_code == 200
    unlisted = flow.register("+92 000 0000299")
    assert unlisted.status_code == 422 and "NOT_ALLOWLISTED" in unlisted.json()["error"]["message"]
    school = plain_account(app, org, "Lahore Lead School (Synthetic)")
    assert add_contact(client, flow.operator, school, TEST_NUMBER).status_code == 201  # now a sourced contact
    sourced = flow.register()
    assert sourced.status_code == 409 and "sourced contact" in sourced.json()["error"]["message"]
    for field in ("phone_number", "body", "campaign_id", "account_id", "recipient_url"):
        forged = flow.preview(str(uuid.uuid4()), flow.template(), extra={field: "+923001234567"})
        assert forged.status_code == 422, field
    assert graph.posts() == [] and sends(app) == 0


# --- WATEST-04 -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("change_after_preview", ["revoke", "suppress", "kill_switch", "allowlist", "connection"])
def test_watest_04_changes_after_preview_block_confirmation(
    app: FastAPI, client: TestClient, flow: Flow, graph: FakeGraph, change_after_preview: str
) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()
    owner_client, csrf = flow.owner
    expected = {
        "revoke": "recipient_revoked", "suppress": "recipient_suppressed", "kill_switch": "test_outbound_disabled",
        "allowlist": "recipient_not_allowlisted", "connection": "connection_mismatch",
    }[change_after_preview]  # fmt: skip
    if change_after_preview == "revoke":
        owner_client.post(f"{API}/test-recipients/{recipient}/revoke", headers=mutation_headers(csrf))
    elif change_after_preview == "suppress":  # an authenticated STOP from the test number itself (P5.2)
        stop = envelope(change(messages=(message("wamid.SYNSTOP0001", sender=TEST_DIGITS, text="STOP"),)))
        assert post(client, stop).status_code == 200
        drain(app)
    elif change_after_preview == "kill_switch":
        configure(app, whatsapp_test_outbound_enabled=False)
    elif change_after_preview == "allowlist":
        configure(app, whatsapp_test_recipients=SecretStr("+920000000999"))
    else:
        configure(app, whatsapp_phone_number_id="200000000000777")
    denied = flow.confirm(created)
    assert denied.status_code == 409 and expected in denied.json()["error"]["message"]
    assert graph.posts() == []
    replay = flow.confirm(created).json()  # denied is final: the recorded outcome stands, a new preview is needed
    assert (replay["state"], replay["denial_reason"], replay["replayed"]) == ("denied", expected, True)
    assert graph.posts() == []


@pytest.mark.parametrize("change_after_preview", ["demoted", "session_revoked"])
def test_watest_04_role_or_session_changes_after_preview_block_confirmation(
    app: FastAPI, org: Org, flow: Flow, graph: FakeGraph, change_after_preview: str
) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()
    with db(app) as session:  # roles and sessions are re-read from Postgres on every request
        if change_after_preview == "demoted":
            session.execute(text("UPDATE users SET role = 'operator' WHERE id = :u"), {"u": org.owner})
        else:
            session.execute(text("UPDATE auth_sessions SET revoked_at = now()"))
        session.commit()
    expected = 403 if change_after_preview == "demoted" else 401
    assert flow.confirm(created).status_code == expected
    assert graph.posts() == []
    with db(app) as session:
        assert session.scalar(select(ProviderTestSend.state)) == "awaiting_confirmation"


# --- WATEST-05 -----------------------------------------------------------------------------------------------------


def test_watest_05_duplicate_concurrent_and_conflicting_confirmations_send_once(
    app: FastAPI, flow: Flow, graph: FakeGraph
) -> None:
    recipient, template = flow.ready()
    body = {"recipient_id": recipient, "template_id": template, "parameters": ["Owner"],
            "idempotency_key": "send-k-0001"}  # fmt: skip
    first = flow.client.post(f"{API}/test-sends", json=body, headers=mutation_headers(flow.operator))
    replay = flow.client.post(f"{API}/test-sends", json=body, headers=mutation_headers(flow.operator))
    assert (first.status_code, replay.status_code, replay.json()["confirmation_nonce"]) == (201, 200, None)
    changed = flow.client.post(f"{API}/test-sends", json=body | {"parameters": ["Other"]},
                               headers=mutation_headers(flow.operator))  # fmt: skip
    assert changed.status_code == 409
    created = first.json()
    assert flow.confirm(created, confirmation_nonce="x" * 43).status_code == 409  # wrong nonce consumes nothing
    statuses: list[int] = []
    barrier = threading.Barrier(2)

    def race() -> None:
        local = TestClient(app, raise_server_exceptions=False)
        csrf = logged_in(local, "owner@r.example")
        barrier.wait(timeout=10)
        statuses.append(flow.confirm(created, who=(local, csrf)).status_code)

    threads = [threading.Thread(target=race) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(statuses) == [200, 200] and len(graph.posts()) == 1  # one Graph call, the other a replay
    again = flow.confirm(created)
    assert again.status_code == 200 and again.json()["replayed"] is True and len(graph.posts()) == 1


# --- WATEST-06 / 07 ------------------------------------------------------------------------------------------------


def test_watest_06_07_acceptance_is_not_delivery_and_statuses_reconcile_out_of_order(
    app: FastAPI, client: TestClient, flow: Flow, graph: FakeGraph
) -> None:
    recipient, template = flow.ready()
    # A status arrives before the operator even confirms (before correlation): it is parked as an observation.
    post(client, envelope(change(statuses=(status(WAMID, "read", 0.5),))))
    drain(app)
    created = flow.preview(recipient, template).json()
    graph.sends.append((200, FakeGraph.accepted("wamid.SYNTESTSEND000000002")))
    accepted = flow.confirm(created).json()
    assert (accepted["state"], accepted["delivery"]) == (
        "provider_accepted", {"status": "accepted_unknown_delivery", "conflict": None},
    )  # fmt: skip
    wamid = accepted["provider_message_id"]
    for state, minutes in (("read", 0.2), ("sent", 0.4), ("delivered", 0.3)):  # read first, then sent, delivered
        post(client, envelope(change(statuses=(status(wamid, state, minutes),))))
        drain(app)
    shown = flow.client.get(f"{API}/test-sends/{created['id']}").json()
    assert shown["delivery"] == {"status": "read", "conflict": None}  # never regresses to sent
    assert [t["status"] for t in shown["timeline"]] == ["sent", "delivered", "read"]
    second = flow.preview(recipient, template, ["Two"]).json()
    graph.sends.append((200, FakeGraph.accepted(WAMID)))  # the id whose status arrived earlier
    reconciled = flow.confirm(second).json()
    assert reconciled["delivery"]["status"] == "read"  # the parked observation is joined on read


# --- WATEST-08 -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "state", "error_class"),
    [
        (UpstreamUncertain(), "indeterminate", "provider_uncertain"),
        ((429, (FIXTURES / "cloud_send_rate_limited.json").read_bytes()), "definitively_rejected", "provider_quota"),
        ((401, (FIXTURES / "cloud_send_unauthorized.json").read_bytes()), "definitively_rejected", "provider_auth"),
        ((200, b'{"messages": []}'), "indeterminate", "provider_uncertain"),
    ],
)
def test_watest_08_timeouts_and_errors_are_typed_and_never_resent(
    app: FastAPI, flow: Flow, graph: FakeGraph, reply: Any, state: str, error_class: str
) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()
    graph.sends.append(reply)
    result = flow.confirm(created).json()
    assert (result["state"], result["error_class"], result["provider_message_id"]) == (state, error_class, None)
    assert flow.confirm(created).json()["replayed"] is True and len(graph.posts()) == 1  # never a blind resend


def test_watest_08_a_stale_reservation_is_only_ever_marked_indeterminate(app: FastAPI, flow: Flow) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()
    with db(app) as session:  # the worker died after reserving, before recording an outcome
        session.execute(
            text("UPDATE provider_test_sends SET state = 'reserved', confirmed_by = requested_by,"
                 " confirmed_at = updated_at WHERE id = :i"),
            {"i": created["id"]},
        )  # fmt: skip
        session.commit()
    owner_client, csrf = flow.owner
    url = f"{API}/test-sends/{created['id']}/mark-indeterminate"
    assert owner_client.post(url, headers=mutation_headers(csrf)).status_code == 409  # too fresh
    app.state.clock.advance(timedelta(minutes=3))
    owner_client.cookies.clear()
    csrf = logged_in(owner_client, "owner@r.example")
    marked = owner_client.post(url, headers=mutation_headers(csrf)).json()
    assert (marked["state"], marked["error_class"]) == ("indeterminate", "provider_uncertain")


# --- WATEST-09 -----------------------------------------------------------------------------------------------------


def test_watest_09_fails_closed_without_test_mode_binding_or_budget(app: FastAPI, flow: Flow, graph: FakeGraph) -> None:
    recipient, template = flow.ready()
    for _ in range(3):
        created = flow.preview(recipient, template, [f"Run {_}"]).json()
        assert flow.confirm(created).json()["state"] == "provider_accepted"
    fourth = flow.preview(recipient, template, ["Run 4"]).json()
    capped = flow.confirm(fourth)
    assert capped.status_code == 409 and "daily_cap_reached" in capped.json()["error"]["message"]
    assert len(graph.posts()) == 3
    for mode in ("simulation", "production"):
        app.state.settings = app.state.settings.model_copy(update={"whatsapp_mode": mode})
        assert flow.sync().status_code == 409
        assert flow.preview(recipient, template, ["Blocked"]).status_code == 409
    status_view = flow.client.get(f"{API}/connection").json()
    assert status_view["live_outbound_enabled"] is False and status_view["test_sending_available"] is False


# --- audit additions -----------------------------------------------------------------------------------------------


def test_watest_02_catalog_errors_never_send(app: FastAPI, flow: Flow, graph: FakeGraph) -> None:
    graph.catalog_error = (429, (FIXTURES / "cloud_send_rate_limited.json").read_bytes())
    assert flow.sync().status_code == 503  # quota: retry later, nothing synced
    graph.catalog_error = (401, (FIXTURES / "cloud_send_unauthorized.json").read_bytes())
    assert flow.sync().status_code == 409  # missing access
    graph.catalog_error = None
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()
    graph.catalog_error = (500, b"{}")  # Meta unavailable at the confirm-time re-check
    denied = flow.confirm(created)
    assert denied.status_code == 409 and "template_check_failed_provider_transient" in denied.json()["error"]["message"]
    assert graph.posts() == []


def test_watest_04_a_number_that_became_a_sourced_contact_is_denied_at_confirm(
    app: FastAPI, org: Org, flow: Flow, graph: FakeGraph
) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()
    school = plain_account(app, org, "Imported School (Synthetic)")
    with db(app) as session:  # e.g. a bulk import that bypassed the API's collision check
        key_id, key = contacts_service.keyring(app.state.settings).current
        session.add(Contact(organization_id=org.id, account_id=school, channel="whatsapp", role="admissions_office",
                            key_id=key_id, address_digest=addresses.digest(key, TEST_NUMBER),
                            address_hint=addresses.mask(TEST_NUMBER), created_by=org.owner,
                            created_at=app.state.clock.now()))  # fmt: skip
        session.commit()
    denied = flow.confirm(created)
    assert denied.status_code == 409 and "recipient_is_sourced_contact" in denied.json()["error"]["message"]
    assert graph.posts() == []


def test_watest_05_expired_previews_and_a_send_in_flight_never_send(app: FastAPI, flow: Flow, graph: FakeGraph) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()
    app.state.clock.advance(timedelta(minutes=11))
    flow.owner[0].cookies.clear()
    flow.owner = (flow.owner[0], logged_in(flow.owner[0], "owner@r.example"))
    flow.client.cookies.clear()
    flow.operator = logged_in(flow.client, "operator@r.example")
    expired = flow.confirm(created)
    assert expired.status_code == 409 and "expired" in expired.json()["error"]["message"]
    assert flow.sync().status_code == 200  # the catalog went stale with the clock
    first = flow.preview(recipient, template, ["One"]).json()
    second = flow.preview(recipient, template, ["Two"]).json()
    with db(app) as session:  # another confirmation is mid-flight (reserved) for this connection
        session.execute(text("UPDATE provider_test_sends SET state = 'reserved', confirmed_by = requested_by,"
                             " confirmed_at = updated_at WHERE id = :i"), {"i": first["id"]})  # fmt: skip
        session.commit()
    busy = flow.confirm(second)
    assert busy.status_code == 409 and "in flight" in busy.json()["error"]["message"]
    assert graph.posts() == []


def test_watest_10_a_fake_graph_receipt_is_never_real_evidence(
    app: FastAPI, client: TestClient, org: Org, flow: Flow, graph: FakeGraph
) -> None:
    from app.release import readiness  # noqa: PLC0415

    recipient, template = flow.ready()
    accepted = flow.confirm(flow.preview(recipient, template).json()).json()
    post(client, envelope(change(statuses=(status(accepted["provider_message_id"], "delivered", 0.1),))))
    drain(app)
    with db(app) as session:
        checks = {c.code: c for c in readiness.checks(session, org.id, app.state.settings, app.state.clock.now())}
        assert checks["real_test_receipt"].status == "BLOCKED_EXTERNAL"  # contract_test: a fake, never WATEST-10
        session.execute(text("UPDATE provider_test_sends SET simulated_transport = false"))  # as if Graph was real
        session.commit()
        checks = {c.code: c for c in readiness.checks(session, org.id, app.state.settings, app.state.clock.now())}
        assert checks["real_test_receipt"].status == "VERIFIED"


# --- audit group G14 -----------------------------------------------------------------------------------------------

APPROVED_PING = {
    "id": "900000000000001", "name": "hermecious_test_ping", "language": "en_US", "category": "UTILITY",
    "status": "APPROVED", "components": [{"type": "BODY", "text": "Hello {{1}}, this is a Hermecious test message."}],
}  # fmt: skip


def audits(app: FastAPI, target: str) -> list[tuple[str, str | None, str]]:
    with db(app) as session:
        rows = session.execute(
            text("SELECT action_type, request_id, details_json::text FROM action_audits WHERE target_id = :t"
                 " ORDER BY recorded_at, id"), {"t": target},
        ).all()  # fmt: skip
    return [(r[0], r[1], r[2]) for r in rows]


@pytest.mark.parametrize("change_during_check", ["suppressed", "revoked"])
def test_watest_04_a_stop_or_revocation_committed_during_the_meta_check_blocks_the_send(
    app: FastAPI, org: Org, flow: Flow, graph: FakeGraph, change_during_check: str
) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()

    done: list[bool] = []

    def change() -> None:  # another session commits while confirm waits for Meta's catalog (first page only)
        if done:
            return
        done.append(True)
        with db(app) as session:
            if change_during_check == "suppressed":
                key_id, key = contacts_service.keyring(app.state.settings).current
                session.execute(
                    text("INSERT INTO suppression_entries (id, organization_id, channel, key_id, address_digest,"
                         " address_hint, reason, created_by, created_at) VALUES (:i, :o, 'whatsapp', :k, :d, :h,"
                         " 'opt_out', :u, now())"),
                    {"i": uuid.uuid4(), "o": org.id, "k": key_id, "d": addresses.digest(key, TEST_NUMBER),
                     "h": addresses.mask(TEST_NUMBER), "u": org.owner},
                )  # fmt: skip
            else:
                session.execute(text("UPDATE provider_test_recipients SET status = 'revoked', revoked_at = now(),"
                                     " version = version + 1"))  # fmt: skip
            session.commit()

    graph.during_catalog = change
    denied = flow.confirm(created)
    expected = "recipient_suppressed" if change_during_check == "suppressed" else "recipient_revoked"
    assert denied.status_code == 409 and expected in denied.json()["error"]["message"], denied.text
    assert graph.posts() == []
    with db(app) as session:
        assert session.scalar(text("SELECT count(*) FROM inbox_threads")) == 0  # a denied send leaves no thread
        assert session.scalar(select(ProviderTestSend.state)) == "denied"


def test_watest_02_a_recategorized_template_is_denied_at_confirm(app: FastAPI, flow: Flow, graph: FakeGraph) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()
    graph.template_override = APPROVED_PING | {"category": "MARKETING"}  # same components, new category
    changed = flow.confirm(created)
    assert changed.status_code == 409 and "template_changed" in changed.json()["error"]["message"]
    other = flow.preview(recipient, template, ["Again"]).json()
    graph.template_override = APPROVED_PING | {"id": "900000000000999"}  # same name, another template
    replaced = flow.confirm(other)
    assert replaced.status_code == 409 and "template_changed" in replaced.json()["error"]["message"]
    graph.template_override = APPROVED_PING  # unchanged: the control case still sends
    assert flow.confirm(flow.preview(recipient, template, ["Third"]).json()).json()["state"] == "provider_accepted"
    assert len(graph.posts()) == 1


def test_watest_03_denials_expiries_and_cancellations_are_audited_without_the_number(
    app: FastAPI, client: TestClient, flow: Flow, graph: FakeGraph
) -> None:
    recipient, template = flow.ready()
    denied = flow.preview(recipient, template).json()
    configure(app, whatsapp_test_outbound_enabled=False)
    assert flow.confirm(denied).status_code == 409
    configure(app)
    cancelled = flow.preview(recipient, template, ["Cancel"]).json()
    assert client.post(f"{API}/test-sends/{cancelled['id']}/cancel",
                       headers=mutation_headers(flow.operator)).status_code == 200  # fmt: skip
    expired = flow.preview(recipient, template, ["Expire"]).json()
    app.state.clock.advance(timedelta(minutes=11))
    flow.owner[0].cookies.clear()
    flow.owner = (flow.owner[0], logged_in(flow.owner[0], "owner@r.example"))
    assert "expired" in flow.confirm(expired).json()["error"]["message"]
    for send, action in ((denied, "whatsapp.test_send_denied"), (cancelled, "whatsapp.test_send_cancelled"),
                         (expired, "whatsapp.test_send_expired")):  # fmt: skip
        rows = [r for r in audits(app, send["id"]) if r[0] == action]
        assert len(rows) == 1, (action, audits(app, send["id"]))
        assert rows[0][1]  # the request id of the attempt
        assert TEST_NUMBER not in rows[0][2] and TEST_DIGITS not in rows[0][2]
    assert '"test_outbound_disabled"' in next(r[2] for r in audits(app, denied["id"]) if r[0].endswith("denied"))
    assert graph.posts() == []


def test_watest_02_catalog_sync_is_rate_limited(app: FastAPI, flow: Flow, graph: FakeGraph) -> None:
    assert flow.sync().status_code == 200
    again = flow.sync()
    assert again.status_code == 429 and int(again.headers["retry-after"]) >= 1
    assert len([c for c in graph.calls if c["method"] == "GET"]) == 2  # the two pages of the first sync only
    app.state.clock.advance(timedelta(seconds=61))
    flow.owner[0].cookies.clear()
    flow.owner = (flow.owner[0], logged_in(flow.owner[0], "owner@r.example"))
    assert flow.sync().status_code == 200


def test_watest_06_diagnostics_show_trace_ids_check_and_acceptance_times_and_the_previewed_text(
    app: FastAPI, flow: Flow, graph: FakeGraph
) -> None:
    recipient, template = flow.ready()
    created = flow.preview(recipient, template).json()
    assert flow.confirm(created).json()["state"] == "provider_accepted"
    shown = flow.client.get(f"{API}/test-sends/{created['id']}").json()
    assert shown["template_checked_at"] and shown["accepted_at"]
    actions = sorted(a["action"] for a in shown["audit"])  # the fixed test clock gives both the same time
    assert actions == ["whatsapp.test_send_confirmed", "whatsapp.test_send_previewed"]
    assert all(a["request_id"] for a in shown["audit"])
    assert shown["preview_text"] == "Hello Owner, this is a Hermecious test message."
    assert shown["catalog_changed_since_preview"] is False
    app.state.clock.advance(timedelta(minutes=2))
    flow.owner[0].cookies.clear()
    flow.owner = (flow.owner[0], logged_in(flow.owner[0], "owner@r.example"))
    graph.template_override = APPROVED_PING | {"components": [{"type": "BODY", "text": "New wording {{1}}."}]}
    assert flow.sync().status_code == 200  # Meta edited the template; the catalog row is updated in place
    later = flow.client.get(f"{API}/test-sends/{created['id']}").json()
    assert later["preview_text"] is None and later["catalog_changed_since_preview"] is True  # never the new text


def test_watest_09_connection_status_reports_the_deployment_flag(app: FastAPI, flow: Flow) -> None:
    status_view = flow.client.get(f"{API}/connection").json()
    assert status_view["live_outbound_enabled"] is app.state.settings.live_outbound_enabled is False
    assert "off" in status_view["production_outreach"]
    app.state.settings = app.state.settings.model_copy(update={"live_outbound_enabled": True})
    flagged = flow.client.get(f"{API}/connection").json()
    assert flagged["live_outbound_enabled"] is True and "enabled" in flagged["production_outreach"]
    assert flow.sync().status_code == 409  # and test sending refuses to run beside it
