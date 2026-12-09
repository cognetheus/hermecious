# ruff: noqa: F401, F811  # the P5.4 inbox fixtures are imported and requested by name
"""P6.5 acceptance AUTO-01..13 (API + real Postgres + the real P1.5 runner, ADR-035). Nothing here can send.

What is real: the P5.2 webhook and inbox worker, the P6.1 classifier, the P6.2 proposer, the P6.3 ownership API and
dispatch fence, the **real** `fence.APPROVAL` (`app.autoreply.service.approved`), P4.3 eligibility, the P5.5 live
gate, the job runner and Postgres. The only fakes: a `FakeTransport` that counts calls, and the production-shaped
`Settings` copy handed only to the fence (`fence_live`, as in test_conversations.py) so the allow path is reachable.

The `conversation.auto_reply` job is held by default (it completes without effect) so a test decides when, and
with which transport, the orchestrator runs: through the runner (`jobs.mode = "fake"` / `"real"`) or directly.
"""

import threading
import uuid
from datetime import timedelta
from typing import Any

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.auth.models import Role
from app.auth.service import Actor
from app.autoreply import orchestrator, transport
from app.autoreply import service as autoreply
from app.autoreply.models import AutoReplyControl, AutoReplyOutcome, ReplyApproval
from app.contacts.models import Contact, ContactPermission, SuppressionEntry
from app.conversations import fence
from app.conversations.models import ConversationOwner, DispatchAttempt
from app.core.errors import Conflict, Forbidden
from app.core.settings import Settings, load_settings
from app.intent import classifier
from app.intent.models import IntentObservationRow, IntentReview
from app.jobs.models import Job
from app.offers import service as offer_service
from app.offers.models import Offer, OfferRevision
from app.release.models import PilotSend
from app.replies import composer
from app.replies.models import ReplyProposalRow
from app.whatsapp.models import ProviderInboundMessage, ProviderTestSend
from tests.integration.auth_helpers import add_user, db, logged_in, mutation_headers
from tests.integration.test_campaigns import plain_account
from tests.integration.test_conversations import FakeTransport, live
from tests.integration.test_eligibility import add_contact, suppress
from tests.integration.test_inbox import API, CONTENT_KEY, inbound, no_egress, only_thread, operator, org, owner
from tests.integration.test_qualification import publish_offer
from tests.integration.test_research import JOHAR, Org
from tests.integration.test_whatsapp_test_sends import configure
from tests.integration.test_whatsapp_webhook import KNOWN, STRANGER, drain

pytestmark = pytest.mark.usefixtures("app")

DEFER = "We are busy with exams right now, message us next month."
REASON = "Checked the draft: fits this school"


@pytest.fixture(autouse=True)
def worker_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker's own validated settings (load_settings) come from the environment, as in production."""
    monkeypatch.setenv("HERMECIOUS_INBOUND_CONTENT_SECRETS", CONTENT_KEY.get_secret_value())
    monkeypatch.setenv("HERMECIOUS_AUTO_REPLIES", "simulation")
    monkeypatch.setenv("HERMECIOUS_REPLY_PROPOSALS", "fixtures")


def fence_live(app: FastAPI, **over: Any) -> Settings:
    """The production-shaped copy from test_conversations, with the P6.5 flag on. Handed only to the fence."""
    return live(app, **{"auto_replies": "simulation", "reply_proposals": "fixtures", **over})


class Jobs:
    """How the runner executes `conversation.auto_reply`: held (no effect), with the fakes, or fully real."""

    def __init__(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
        self.mode, self.transport, self.handled = "hold", FakeTransport(), 0
        self.load: Any = None  # "real" mode: the worker's settings loader (default: the environment)
        real = orchestrator.handle

        def handle(session: Any, ctx: Any, payload: Any) -> dict[str, Any]:
            self.handled += 1
            if self.mode == "hold":
                return {"outcome": "held"}
            if self.mode == "real":
                return real(session, ctx, payload) if self.load is None else real(session, ctx, payload, load=self.load)
            return real(
                session,
                ctx,
                payload,
                fence_settings=lambda _s: fence_live(app),
                transport_factory=lambda _s: self.transport,
            )

        monkeypatch.setattr(orchestrator, "handle", handle)


@pytest.fixture
def jobs(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> Jobs:
    return Jobs(app, monkeypatch)


class World:
    """A synthetic school's contact writes; operator A drafts, operator B approves; the owner sets the control."""

    def __init__(
        self,
        app: FastAPI,
        client: TestClient,
        org: Org,
        operator: str,
        *,
        body: str = DEFER,
        sender: str = KNOWN,
        synthetic: bool = True,
        on: bool = True,
    ) -> None:
        self.app, self.client, self.org, self.operator = app, client, org, operator
        configure(
            app,
            inbound_content_secrets=CONTENT_KEY,
            reply_proposals="fixtures",
            **({"auto_replies": "simulation"} if on else {}),
        )
        self.offer = publish_offer(app, org)
        account = (
            org.account("Auto Reply School (Synthetic)", "Johar Town", JOHAR)
            if synthetic
            else plain_account(app, org, "Auto Reply School")
        )
        made = add_contact(client, operator, account, "+" + KNOWN)
        assert made.status_code == 201, made.text
        self.contact, self.account = made.json()["id"], account
        self.wamids = 0
        self.message = self.say(body, sender=sender)
        self.thread = only_thread(client)["id"]
        self.operator2 = add_user(app, org.id, "operator2@r.example", role=Role.OPERATOR)
        self.approver = TestClient(app, raise_server_exceptions=False)
        self.approver_csrf = logged_in(self.approver, "operator2@r.example")
        self.owner = TestClient(app, raise_server_exceptions=False)
        self.owner_csrf = logged_in(self.owner, "owner@r.example")
        self.proposal = ""

    def advance(self, delta: timedelta) -> None:
        """Move the fixed clock; sessions expire too (idle 8h), so every client logs in again."""
        self.app.state.clock.advance(delta)
        self.operator = logged_in(self.client, "operator@r.example")
        self.approver_csrf = logged_in(self.approver, "operator2@r.example")
        self.owner_csrf = logged_in(self.owner, "owner@r.example")

    # --- conversation ------------------------------------------------------------------------------------------------

    def say(self, body: str, *, sender: str = KNOWN, minutes_ago: float = 2, process: bool = True) -> str:
        self.wamids += 1
        wamid = f"wamid.SYNAUTO{self.wamids:04d}{uuid.uuid4().hex[:6]}"
        inbound(self.client, wamid, sender=sender, body=body, minutes_ago=minutes_ago)
        if not process:
            return ""
        drain(self.app)
        with db(self.app) as session:
            found = session.scalar(
                select(ProviderInboundMessage.id).where(ProviderInboundMessage.provider_message_id == wamid)
            )
        assert found is not None
        return str(found)

    def propose(self, message: str | None = None, *, client: TestClient | None = None, csrf: str | None = None) -> str:
        made = (client or self.client).post(
            f"{API}/messages/{message or self.message}/reply-proposals",
            json={},
            headers=mutation_headers(csrf or self.operator),
        )
        assert made.status_code in (200, 201), made.text
        self.proposal = made.json()["id"]
        return self.proposal

    def items(self, message: str | None = None) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.client.get(
            f"{API}/messages/{message or self.message}/reply-proposals"
        ).json()["items"]
        return found

    def current(self) -> dict[str, Any]:
        return next(i for i in self.items() if i["id"] == self.proposal)

    def state(self, client: TestClient | None = None) -> dict[str, Any]:
        found: dict[str, Any] = (client or self.client).get(f"{API}/threads/{self.thread}/ownership").json()
        return found

    def command(self, name: str, reason: str = "manual") -> Any:
        body = {
            "command": name,
            "expected_revision": self.state()["revision"],
            "reason": reason,
            "idempotency_key": f"own-{uuid.uuid4().hex[:12]}",
        }
        return self.client.post(
            f"{API}/threads/{self.thread}/ownership", json=body, headers=mutation_headers(self.operator)
        )

    def to_agent(self) -> None:
        if self.state()["state"] != "human_owned":
            assert self.command("takeover", "operator_takeover").status_code == 200
        released = self.command("release_to_agent", "agent_release_approved")
        assert released.json()["state"] == "agent_owned", released.text

    def generation(self) -> int:
        return int(self.state()["owner_generation"])

    # --- P6.5 routes -------------------------------------------------------------------------------------------------

    def control(
        self,
        command: str,
        *,
        client: TestClient | None = None,
        csrf: str | None = None,
        key: str | None = None,
        **body: Any,
    ) -> Any:
        c = client or self.owner
        seq = c.get(f"{API}/auto-replies").json()
        expected = body.pop("expected_seq", seq["control"]["seq"] if seq.get("control") else 0)
        payload = {
            "command": command,
            "expected_seq": expected,
            "reason": "Owner decision for the simulation",
            "idempotency_key": key or f"ctl-{uuid.uuid4().hex[:12]}",
            **body,
        }
        return c.post(f"{API}/auto-replies", json=payload, headers=mutation_headers(csrf or self.owner_csrf))

    def enable(self, intents: tuple[str, ...] = ("defer",), threshold: str = "human_each", **body: Any) -> Any:
        made = self.control("enable", intents=list(intents), threshold=threshold, **body)
        assert made.status_code == 200, made.text
        return made

    def approve(
        self,
        *,
        client: TestClient | None = None,
        csrf: str | None = None,
        digest: str | None = None,
        generation: int | None = None,
        reason: str = REASON,
        key: str | None = None,
        proposal: str | None = None,
        message: str | None = None,
    ) -> Any:
        body = {
            "content_digest": digest or self.current()["content_digest"],
            "expected_owner_generation": self.generation() if generation is None else generation,
            "reason": reason,
            "idempotency_key": key or f"apv-{uuid.uuid4().hex[:12]}",
        }
        url = f"{API}/messages/{message or self.message}/reply-proposals/{proposal or self.proposal}/approve"
        return (client or self.approver).post(url, json=body, headers=mutation_headers(csrf or self.approver_csrf))

    # --- the job and the fence ---------------------------------------------------------------------------------------

    def run_job(
        self,
        transport_: Any = None,
        *,
        fence_settings: Any = None,
        job_id: uuid.UUID | None = None,
        org: uuid.UUID | None = None,
        proposal: str | None = None,
    ) -> dict[str, Any]:
        """The orchestrator itself, with the worker's validated settings (as `handle` loads them)."""
        with db(self.app) as session:
            return orchestrator.run(
                session,
                org=org or self.org.id,
                proposal_id=uuid.UUID(proposal or self.proposal),
                job_id=job_id,
                settings=load_settings(),
                fence_settings=fence_settings or (lambda _s: fence_live(self.app)),
                transport=transport_ if transport_ is not None else FakeTransport(),
                now=self.app.state.clock.now(),
            )

    def connection(self) -> uuid.UUID:
        with db(self.app) as session:
            found = session.scalar(
                select(ProviderInboundMessage.provider_connection_id).where(
                    ProviderInboundMessage.id == uuid.UUID(self.message)
                )
            )
        assert found is not None
        return found

    def enqueue(
        self, *, key: str | None = None, contact: str | None = None, purpose: str = "service_reply"
    ) -> uuid.UUID:
        """A hand-enqueued attempt (not through the orchestrator)."""
        with db(self.app) as session:
            attempt = fence.enqueue(
                session,
                org=self.org.id,
                thread_id=uuid.UUID(self.thread),
                reply_proposal_id=uuid.UUID(self.proposal),
                contact_id=uuid.UUID(contact or self.contact),
                connection_id=self.connection(),
                purpose=purpose,
                trace_id="trace-test",
                idempotency_key=key or f"att-{uuid.uuid4().hex[:12]}",
                now=self.app.state.clock.now(),
            )
            return attempt.id

    def check(self, attempt: uuid.UUID, settings: Settings | None = None) -> fence.Decision:
        with db(self.app) as session:
            return fence.final_check(
                session,
                org=self.org.id,
                attempt_id=attempt,
                expected_generation=self.generation(),
                settings=settings or fence_live(self.app),
                now=self.app.state.clock.now(),
            )

    def status(self, attempt: uuid.UUID | None = None, settings: Settings | None = None) -> autoreply.Status:
        with db(self.app) as session:
            proposal = session.get(ReplyProposalRow, uuid.UUID(self.proposal))
            assert proposal is not None
            row = session.scalar(select(ConversationOwner).where(ConversationOwner.thread_id == uuid.UUID(self.thread)))
            found = session.get(DispatchAttempt, attempt) if attempt else None
            return autoreply.status(
                session,
                self.org.id,
                proposal,
                owner=row,
                attempt=found,
                settings=settings or fence_live(self.app),
                now=self.app.state.clock.now(),
            )

    def attempts(self) -> list[DispatchAttempt]:
        with db(self.app) as session:
            return list(
                session.scalars(
                    select(DispatchAttempt)
                    .where(DispatchAttempt.reply_proposal_id == uuid.UUID(self.proposal))
                    .order_by(DispatchAttempt.created_at)
                )
            )

    def receipts(self) -> list[ReplyApproval]:
        with db(self.app) as session:
            return list(
                session.scalars(
                    select(ReplyApproval)
                    .where(ReplyApproval.proposal_id == uuid.UUID(self.proposal))
                    .order_by(ReplyApproval.seq)
                )
            )

    def outcomes(self) -> list[AutoReplyOutcome]:
        with db(self.app) as session:
            return list(
                session.scalars(
                    select(AutoReplyOutcome)
                    .where(AutoReplyOutcome.proposal_id == uuid.UUID(self.proposal))
                    .order_by(AutoReplyOutcome.created_at)
                )
            )

    def actor(self, user: uuid.UUID, role: Role = Role.OPERATOR) -> Actor:
        return Actor(user_id=user, organization_id=self.org.id, role=role, session_id=uuid.uuid4(), verifier="v")


def republish(app: FastAPI, org: Org, offer: uuid.UUID) -> None:
    """A new published revision (changed content) of the offer a draft is bound to: its knowledge digest changes."""
    with db(app) as session:
        current = session.get(Offer, offer)
        assert current is not None and current.published_revision_id is not None
        pinned = session.get(OfferRevision, current.published_revision_id)
        assert pinned is not None
        content = offer_service.content_of(pinned).model_copy(update={"capability_version": "caps-2026-11"})
        offer_service.create_revision(
            session,
            actor=org.actor,
            clock=app.state.clock,
            offer_id=offer,
            expected_version=current.version,
            content=content,
        )
        session.refresh(current)
        offer_service.publish(
            session,
            actor=org.actor,
            clock=app.state.clock,
            offer_id=offer,
            revision_number=pinned.revision + 1,
            expected_version=current.version,
        )


def auto_jobs(app: FastAPI) -> list[tuple[str, str]]:
    with db(app) as session:
        return sorted(
            (j.idempotency_key, j.status)
            for j in session.scalars(select(Job).where(Job.job_type == "conversation.auto_reply"))
        )


def count(app: FastAPI, model: type[Any]) -> int:
    with db(app) as session:
        return int(session.scalar(select(func.count()).select_from(model)) or 0)


def side_effects(app: FastAPI) -> dict[str, int]:
    return {m.__name__: count(app, m) for m in (PilotSend, ProviderTestSend, SuppressionEntry, ContactPermission)}


def tables(app: FastAPI) -> tuple[int, int, int]:
    return count(app, AutoReplyControl), count(app, ReplyApproval), count(app, AutoReplyOutcome)


@pytest.fixture
def world(app: FastAPI, client: TestClient, org: Org, operator: str, jobs: Jobs) -> World:
    return World(app, client, org, operator)


def approved_world(w: World) -> None:
    """Control `["defer"]`, `human_each`; released to the agent; drafted by A; approved by B."""
    w.enable()
    w.to_agent()
    w.propose()
    made = w.approve()
    assert made.status_code == 201, made.text


# --- AUTO-01 -------------------------------------------------------------------------------------------------------


def test_auto_01_off_by_default_and_deny_by_default(
    app: FastAPI,
    client: TestClient,
    org: Org,
    operator: str,
    jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    no_egress: list[str],
) -> None:
    monkeypatch.setenv("HERMECIOUS_AUTO_REPLIES", "off")
    w = World(app, client, org, operator, on=False)
    assert app.state.settings.auto_replies == "off"  # the deployment default
    w.propose()
    with db(app) as session:
        assert set(session.scalars(select(Job.job_type))) <= {"provider_inbox.process"}  # nothing enqueued
    w.to_agent()
    refused = w.approve()
    assert refused.status_code == 409 and refused.json()["error"]["message"] == "auto_replies_off"
    assert w.control("enable", intents=["defer"]).status_code == 409  # nobody can start it while the flag is off
    assert w.state()["auto_replies"] == "disabled"
    view = client.get(f"{API}/auto-replies").json()
    assert (view["flag"], view["state"], view["control"]) == ("off", "disabled", None)
    assert view["codes"][:2] == ["auto_replies_off", "control_disabled"] and view["simulation_only"] is True
    approval = w.current()["approval"]
    assert approval["state"] == "not_approved" and approval["codes"][0] == "auto_replies_off"
    # The real APPROVAL denies: with the deployment's own flag off, and with the flag on but no control row.
    for settings in (live(app), fence_live(app)):
        decision = w.check(w.enqueue(), settings)
        assert not decision.allow and decision.reasons == ["reply_not_approved"]
    assert "control_disabled" in w.status(settings=fence_live(app)).codes
    assert tables(app) == (0, 0, 0) and jobs.handled == 0 and no_egress == []


def test_auto_01_a_worker_restarted_with_the_flag_off_records_disabled(world: World, app: FastAPI, jobs: Jobs) -> None:
    """A job queued while the flag was on, run by a worker restarted with the flag off and a provider WhatsApp mode
    (a valid combination): the job records `disabled` and builds no transport (whose guard would refuse)."""
    approved_world(world)
    jobs.mode = "real"
    jobs.load = lambda: load_settings().model_copy(update={"auto_replies": "off", "whatsapp_mode": "provider_test"})
    with pytest.raises(transport.AutoReplyTransportForbidden):  # the guard is still there
        transport.SimulationTransport(jobs.load())
    drain(app)
    (outcome,) = world.outcomes()
    assert (outcome.outcome, outcome.codes) == ("disabled", ["auto_replies_off"])
    assert auto_jobs(app) == [(f"auto_reply.{world.proposal}.approval-1", "succeeded")]
    assert world.attempts() == []


def test_auto_01_an_enabled_control_left_behind_enqueues_nothing_once_the_flag_is_off(
    world: World, app: FastAPI
) -> None:
    """A `policy_low_risk` control enabled while the flag was on outlives a restart with the flag off: new drafts
    must not enqueue `conversation.auto_reply` (plan §14: `on_proposed` ignoring the flag survived without this)."""
    w = world
    w.enable(threshold="policy_low_risk")
    w.to_agent()
    configure(app, inbound_content_secrets=CONTENT_KEY, reply_proposals="fixtures", auto_replies="off")
    w.propose()
    assert w.current()["proposal"]["status"] == "proposed"  # an eligible-looking draft, not an abstention
    assert auto_jobs(app) == []


# --- AUTO-02 -------------------------------------------------------------------------------------------------------


def test_auto_02_runtime_real_inbound_blocked(world: World, app: FastAPI) -> None:
    approved_world(world)
    found = world.status(settings=fence_live(app, reply_proposals="inbound"))  # a copy skips the startup validator
    assert found.state == "not_approved" and "real_inbound_blocked" in found.codes
    decision = world.check(world.enqueue(), fence_live(app, reply_proposals="inbound"))
    assert decision.reasons == ["reply_not_approved"]
    assert world.status(settings=fence_live(app)).codes == []  # the same receipt is valid in fixtures mode


def test_auto_02_a_draft_whose_message_cannot_be_read_is_never_approved(world: World, app: FastAPI) -> None:
    """Fail closed: if the drafted message cannot be read (the FK makes this unreachable today), nothing approves."""
    approved_world(world)
    with db(app) as session:
        proposal = session.get(ReplyProposalRow, uuid.UUID(world.proposal))
        assert proposal is not None
        session.expunge(proposal)  # a detached copy, never flushed
        proposal.inbound_message_id = uuid.uuid4()
        owner = session.scalar(select(ConversationOwner).where(ConversationOwner.thread_id == uuid.UUID(world.thread)))
        found = autoreply.status(session, world.org.id, proposal, owner=owner, attempt=None,
                                 settings=fence_live(app), now=app.state.clock.now())  # fmt: skip
    assert found.state == "not_approved" and "inbound_missing" in found.codes


def test_auto_02_a_real_account_is_never_low_risk(
    app: FastAPI, client: TestClient, org: Org, operator: str, jobs: Jobs
) -> None:
    w = World(app, client, org, operator, synthetic=False)  # fixtures mode alone does not prove the data synthetic
    w.enable(threshold="policy_low_risk")
    w.to_agent()
    w.propose()
    assert "not_low_risk:real_inbound" in w.current()["approval"]["codes"]
    refused = w.approve()
    assert refused.status_code == 409 and refused.json()["error"]["message"] == "not_low_risk:real_inbound"
    jobs.mode = "fake"
    drain(app)  # the policy job runs through the runner
    (outcome,) = w.outcomes()
    assert outcome.outcome == "skipped" and "not_low_risk:real_inbound" in outcome.codes
    assert w.receipts() == [] and w.attempts() == [] and jobs.transport.calls == []


# --- AUTO-03 -------------------------------------------------------------------------------------------------------


def test_auto_03_control_commands(world: World, app: FastAPI, client: TestClient, org: Org) -> None:
    w = world
    assert w.control("enable", client=client, csrf=w.operator, intents=["defer"]).status_code == 403  # owner only
    observer = TestClient(app, raise_server_exceptions=False)
    observer_csrf = logged_in(observer, "observer@r.example")
    assert w.control("enable", client=observer, csrf=observer_csrf, intents=["defer"]).status_code == 403
    assert w.control("disable", client=observer, csrf=observer_csrf).status_code == 403
    assert observer.get(f"{API}/auto-replies").status_code == 200  # everyone may see the state
    no_csrf = w.owner.post(
        f"{API}/auto-replies",
        json={"command": "disable", "expected_seq": 0, "reason": "stop", "idempotency_key": "ctl-nocsrf-01"},
    )
    assert no_csrf.status_code == 403
    machine = Actor(user_id=org.owner, organization_id=org.id, role=Role.OWNER, session_id=uuid.uuid4(), verifier="")
    with db(app) as session, pytest.raises(Forbidden):  # a job, classifier or model cannot start auto-replies
        autoreply.set_control(
            session,
            actor=machine,
            clock=app.state.clock,
            settings=app.state.settings,
            command="enable",
            threshold="human_each",
            intents=["defer"],
            max_auto_per_thread_24h=1,
            max_auto_per_org_24h=1,
            expires_in_days=7,
            expected_seq=0,
            reason="machine",
            idempotency_key="ctl-machine-01",
        )
    for bad in ([], ["opt_out"], ["defer", "defer"], ["shout"]):
        assert w.control("enable", intents=bad).status_code == 422, bad
    assert w.control("enable", intents=["defer"], expires_in_days=31).status_code == 422
    assert w.control("enable", intents=["defer"], max_auto_per_org_24h=21).status_code == 422
    assert w.control("enable", intents=["defer"], recipient="+920000000101").status_code == 422  # extra field
    enabled = w.control("enable", intents=["defer"], key="ctl-enable-0001")
    assert enabled.status_code == 200 and enabled.json()["applied"] is True
    control = enabled.json()["control"]
    assert (control["seq"], control["decision"], control["threshold"], control["intents"]) == (
        1,
        "enabled",
        "human_each",
        ["defer"],
    )
    assert (control["classifier_version"], control["composer_version"]) == (
        classifier.CLASSIFIER_VERSION,
        composer.COMPOSER_VERSION,
    )  # pinned at enable
    assert enabled.json()["state"] == "simulation_only" and control["caps"] == {"per_thread_24h": 1, "per_org_24h": 1}
    replay = w.control("enable", intents=["defer"], key="ctl-enable-0001", expected_seq=0)
    assert replay.status_code == 200 and replay.json()["applied"] is False and replay.json()["control"]["seq"] == 1
    changed = w.control("enable", intents=["defer", "objection"], key="ctl-enable-0001", expected_seq=0)
    assert changed.status_code == 409  # same key, different request
    assert w.control("disable", expected_seq=0).status_code == 409  # stale expected_seq
    configure(app, auto_replies="off")  # stopping works even with the deployment flag off
    stopped = w.control("disable", client=client, csrf=w.operator)
    assert stopped.status_code == 200 and stopped.json()["control"]["decision"] == "disabled"
    assert [h["seq"] for h in stopped.json()["history"]] == [2, 1]
    with db(app) as session:
        audits = sorted(
            session.scalars(text("SELECT action_type FROM action_audits WHERE action_type LIKE 'auto_reply.%'"))
        )
        user = session.scalar(text("SELECT id FROM users WHERE email_canonical = 'owner@r.example'"))
    assert audits == ["auto_reply.disabled", "auto_reply.enabled"]
    for statement in ("UPDATE auto_reply_controls SET reason = 'changed'", "DELETE FROM auto_reply_controls"):
        with db(app) as session, pytest.raises(DBAPIError):  # append-only
            session.execute(text(statement))
            session.commit()
    for intents, days in (("{opt_out}", 7), ("{defer}", 31)):  # the database refuses what the API refuses
        with db(app) as session, pytest.raises(DBAPIError) as refused:
            session.execute(
                text(
                    "INSERT INTO auto_reply_controls (id, organization_id, seq, decision, threshold, intents,"
                    " max_auto_per_thread_24h, max_auto_per_org_24h, classifier_version, composer_version,"
                    " policy_version, expires_at, actor_id, reason, idempotency_key, request_digest, created_at)"
                    " VALUES (gen_random_uuid(), :org, 9, 'enabled', 'human_each', CAST(:intents AS varchar[]), 1, 1,"
                    " 'intent-rules-1.3', 'x', 'auto-reply-policy-1.0', now() + make_interval(days => :days), :user,"
                    " 'raw insert', 'ctl-raw-00001', repeat('a', 64), now())"
                ),
                {"org": org.id, "intents": intents, "days": days, "user": user},
            )
            session.commit()
        assert isinstance(refused.value.orig, psycopg.errors.CheckViolation)


# --- AUTO-04 -------------------------------------------------------------------------------------------------------


def test_auto_04_human_path_simulated(world: World, app: FastAPI, jobs: Jobs, no_egress: list[str]) -> None:
    w = world
    w.enable()
    w.to_agent()
    w.propose()
    p = w.current()
    assert (p["proposal"]["intent"], p["proposal"]["status"], p["sent"], p["label"]) == (
        "defer",
        "proposed",
        False,
        "DRAFT — NOT SENT",
    )
    assert p["approval"]["codes"] == ["approval_missing"]
    before = side_effects(app)
    assert w.approve(digest="0" * 64).json()["error"]["message"] == "content_changed"
    assert w.approve(generation=w.generation() + 1).json()["error"]["message"] == "owner_generation_changed"
    made = w.approve()
    assert made.status_code == 201, made.text
    body = made.json()
    assert (body["kind"], body["seq"], body["status"], body["simulation_only"]) == (
        "human",
        1,
        {"state": "approved", "codes": []},
        True,
    )
    jobs.mode = "fake"
    drain(app)  # the real runner executes the approval's job with the fakes
    (attempt,) = w.attempts()
    assert (attempt.transport, attempt.purpose, attempt.state, attempt.version) == (
        "simulation",
        "service_reply",
        "accepted",
        4,
    )  # queued -> submitting -> (claimed) -> accepted
    assert attempt.contact_id == uuid.UUID(w.contact) and attempt.provider_connection_id == w.connection()
    assert attempt.idempotency_key == f"auto_reply.{w.proposal}" and jobs.transport.calls == [attempt.id]
    (outcome,) = w.outcomes()
    (receipt,) = w.receipts()
    assert (outcome.outcome, outcome.codes, outcome.attempt_id, outcome.approval_id) == (
        "accepted",
        [],
        attempt.id,
        receipt.id,
    )
    assert outcome.job_id is not None and receipt.reviewer_id == w.operator2 and receipt.simulation_only
    assert side_effects(app) == before and no_egress == []
    with db(app) as session:
        audits = sorted(session.scalars(text("SELECT action_type FROM action_audits WHERE action_type LIKE 'reply.%'")))
    assert audits == ["reply.approved", "reply.proposed"]
    again = w.approve()
    assert again.status_code == 409 and again.json()["error"]["message"] == "draft_already_attempted"
    # All three tables are append-only, for UPDATE and for DELETE (each table has a row here). The error must be the
    # trigger's, not a constraint's (a DELETE on reply_approvals could otherwise fail on the outcome FK first).
    append_only = (
        (AutoReplyControl, "UPDATE auto_reply_controls SET reason = 'changed'"),
        (AutoReplyControl, "DELETE FROM auto_reply_controls"),
        (ReplyApproval, "UPDATE reply_approvals SET reason = 'changed'"),
        (ReplyApproval, "DELETE FROM reply_approvals"),
        (AutoReplyOutcome, "UPDATE auto_reply_outcomes SET codes = '{}'"),
        (AutoReplyOutcome, "DELETE FROM auto_reply_outcomes"),
    )
    for model, statement in append_only:
        assert count(app, model) >= 1  # the trigger fires only on an existing row
        table = model.__tablename__
        with db(app) as session, pytest.raises(DBAPIError, match=f"{table} is append-only") as refused:
            session.execute(text(statement))
            session.commit()
        assert isinstance(refused.value.orig, psycopg.errors.CheckViolation), statement  # the trigger, not an FK
    assert w.state()["auto_replies"] == "simulation_only"


def test_auto_04_real_settings_live_gate_denies(
    world: World, app: FastAPI, jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[uuid.UUID] = []
    monkeypatch.setattr(transport.SimulationTransport, "submit", lambda self, attempt_id: calls.append(attempt_id))
    approved_world(world)
    jobs.mode = "real"  # the real handler: validated worker settings and the SimulationTransport
    drain(app)
    (outcome,) = world.outcomes()
    assert outcome.outcome == "denied" and outcome.codes[0].startswith("live_gate_"), outcome.codes
    (attempt,) = world.attempts()
    assert attempt.state == "denied" and (attempt.deny_reason or "").startswith("live_gate_")
    assert calls == []


# --- AUTO-05 -------------------------------------------------------------------------------------------------------


def test_auto_05_policy_path_and_four_eyes(world: World, app: FastAPI, client: TestClient, jobs: Jobs) -> None:
    w = world
    w.enable(threshold="policy_low_risk", max_auto_per_thread_24h=1, max_auto_per_org_24h=1)
    w.to_agent()
    w.propose()
    with db(app) as session:
        keys = set(session.scalars(select(Job.idempotency_key).where(Job.job_type == "conversation.auto_reply")))
    assert keys == {f"auto_reply.{w.proposal}.proposed"}  # proposing enqueued the job in the same commit
    jobs.mode = "fake"
    drain(app)
    (receipt,) = w.receipts()
    assert (receipt.kind, receipt.reviewer_id, receipt.reason) == ("policy", None, None)
    assert receipt.expires_at - receipt.approved_at == timedelta(minutes=15)
    (outcome,) = w.outcomes()
    assert outcome.outcome == "accepted" and len(jobs.transport.calls) == 1
    with db(app) as session:  # a machine receipt is never written under a person's name
        audits = set(session.scalars(text("SELECT action_type FROM action_audits")))
    assert "reply.approved" not in audits and not [a for a in audits if "policy" in a]
    first = w.proposal
    # Caps (1 per thread, 1 per organization, per 24h): the next eligible draft is not auto-approved.
    w.message = w.say("Still busy, maybe next week", minutes_ago=1)
    w.propose()
    drain(app)
    (capped,) = w.outcomes()
    assert capped.outcome == "skipped" and capped.codes == ["cap_thread", "cap_org"]
    assert w.receipts() == [] and len(jobs.transport.calls) == 1
    # Switching the threshold to human_each is a new control: the old policy receipt no longer approves anything.
    w.enable(threshold="human_each")
    w.proposal = first
    with db(app) as session:
        message = session.scalar(
            select(ReplyProposalRow.inbound_message_id).where(ReplyProposalRow.id == uuid.UUID(first))
        )
    w.message = str(message)
    codes = w.status().codes
    assert "control_changed" in codes and "threshold_requires_human" in codes
    # Under human_each, the person who requested a draft cannot approve it (four-eyes).
    w.message = w.say("Busy right now, maybe next month", minutes_ago=0.5)
    w.propose()
    own = w.approve(client=client, csrf=w.operator)
    assert own.status_code == 403 and "four_eyes" in own.json()["error"]["message"]
    assert w.approve().status_code == 201  # a second person may


def test_auto_05_caps_are_linearized_under_concurrency(
    world: World, app: FastAPI, client: TestClient, jobs: Jobs
) -> None:
    """Two eligible drafts in two different conversations of one organization, org cap 1: exactly one policy
    receipt, never two. Different threads, so their thread row locks cannot serialize the racers; only the
    organization's exclusive cap lock does (plan §14: removing it must fail this test)."""
    w = world
    w.enable(threshold="policy_low_risk", max_auto_per_thread_24h=3, max_auto_per_org_24h=1)
    w.to_agent()
    first = w.propose()
    other = "920000000102"  # a second known contact of the same synthetic school: a second conversation
    made = add_contact(client, w.operator, w.account, "+" + other)
    assert made.status_code == 201, made.text
    w.message = w.say(DEFER, sender=other)
    (w.thread,) = [t["id"] for t in client.get(f"{API}/threads").json()["items"] if t["id"] != w.thread]
    w.to_agent()
    second = w.propose()
    barrier = threading.Barrier(2)
    results: list[Any] = []
    with db(app) as session:
        threads = {
            session.scalar(select(ReplyProposalRow.thread_id).where(ReplyProposalRow.id == uuid.UUID(p)))
            for p in (first, second)
        }
    assert len(threads) == 2  # the racers hold different thread locks

    def grant(proposal_id: str) -> None:
        with db(app) as session:
            proposal = session.get(ReplyProposalRow, uuid.UUID(proposal_id))
            assert proposal is not None
            owner = session.scalar(select(ConversationOwner).where(ConversationOwner.thread_id == proposal.thread_id))
            assert owner is not None
            barrier.wait(timeout=10)
            results.append(
                autoreply.grant_policy(session, w.org.id, proposal, owner, load_settings(), app.state.clock.now())
            )

    racers = [threading.Thread(target=grant, args=(p,)) for p in (first, second)]
    for t in racers:
        t.start()
    for t in racers:
        t.join(timeout=30)
    granted = [r for r in results if isinstance(r, ReplyApproval)]
    refused = [r for r in results if isinstance(r, list)]
    assert len(granted) == 1 and refused == [["cap_org"]] and count(app, ReplyApproval) == 1


def test_auto_05_a_human_approval_racing_the_policy_job_is_recorded_truthfully(
    world: World, app: FastAPI, jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A human receipt commits between the policy job's unlocked status read and `grant_policy`: the job records
    `already_approved`, never a false `threshold_requires_human`; exactly one dispatch follows (the fixed key)."""
    w = world
    w.enable(threshold="policy_low_risk")
    w.to_agent()
    w.propose()
    digest, generation = w.current()["content_digest"], w.generation()
    real = autoreply.status
    fired: list[Any] = []

    def status(*args: Any, **kwargs: Any) -> autoreply.Status:
        found = real(*args, **kwargs)
        if not fired:  # the orchestrator's first, unlocked read: operator B approves right after it
            fired.append(found.codes)
            fired.append(w.approve(digest=digest, generation=generation).status_code)
        return found

    monkeypatch.setattr(autoreply, "status", status)
    fake = FakeTransport()
    result = w.run_job(fake)
    monkeypatch.setattr(autoreply, "status", real)
    assert fired == [["approval_missing"], 201]
    assert result == {"outcome": "skipped", "codes": ["already_approved"]} and fake.calls == []
    (receipt,) = w.receipts()
    assert receipt.kind == "human" and w.attempts() == []
    jobs.mode = "fake"
    drain(app)  # the queued `.proposed` and `approval-1` jobs: one of them dispatches, the other finds the attempt
    (attempt,) = w.attempts()
    assert attempt.state == "accepted" and jobs.transport.calls == [attempt.id]
    assert not [o for o in w.outcomes() if "threshold_requires_human" in o.codes]


# --- AUTO-06 -------------------------------------------------------------------------------------------------------


CASES = {
    "two_intents_medium": (
        "Sounds good but we are busy, next month",
        KNOWN,
        ("defer",),
        "not_low_risk:secondary_intent",
    ),
    "sensitive_flag": (
        "Ali ka roll number 1234 hai, busy right now, next month",
        KNOWN,
        ("defer",),
        "not_low_risk:safety_flag",
    ),
    "intent_not_allowed": ("fees module hai?", KNOWN, ("defer",), "not_low_risk:intent_not_allowed"),
    "corrected_review": (DEFER, KNOWN, ("defer",), "not_low_risk:intent_corrected"),
    "classifier_version": (DEFER, KNOWN, ("defer",), "policy_version_changed"),
    "escalates": ("Talk to your manager, fees module hai?", KNOWN, ("needs_details",), "not_low_risk:escalates"),
    "unmatched_contact": (DEFER, STRANGER, ("defer",), "not_low_risk:unmatched_contact"),
}


@pytest.mark.parametrize("case", list(CASES))
def test_auto_06_threshold_miss(
    app: FastAPI, client: TestClient, org: Org, operator: str, jobs: Jobs, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    body, sender, intents, code = CASES[case]
    w = World(app, client, org, operator, body=body, sender=sender)
    w.enable(intents, threshold="policy_low_risk")
    w.to_agent()
    w.propose()
    if case == "corrected_review":
        (entry,) = client.get(f"{API}/threads/{w.thread}").json()["entries"]
        reviewed = client.post(
            f"{API}/messages/{w.message}/intent-review",
            headers=mutation_headers(operator),
            json={
                "observation_id": entry["intent"]["observation_id"],
                "decision": "corrected",
                "corrected_primary": "not_interested",
            },
        )
        assert reviewed.status_code == 201, reviewed.text
    if case == "classifier_version":
        monkeypatch.setattr(classifier, "CLASSIFIER_VERSION", "intent-rules-9.9")
    codes = w.current()["approval"]["codes"]
    assert code in codes, codes
    refused = w.approve()
    assert refused.status_code == 409 and refused.json()["error"]["message"] == codes[0], refused.text
    was_proposed = w.current()["proposal"]["status"] == "proposed"  # only then did on_proposed enqueue the job
    jobs.mode = "fake"
    drain(app)  # the policy job (if the draft was proposed) skips: no receipt, no attempt
    assert w.receipts() == [] and w.attempts() == [] and jobs.transport.calls == []
    if was_proposed:  # the job ran and recorded why it skipped (a crashed or lost job would leave no row)
        (outcome,) = w.outcomes()
        assert outcome.outcome == "skipped" and code in outcome.codes, outcome.codes
        assert auto_jobs(app) == [(f"auto_reply.{w.proposal}.proposed", "succeeded")]
    else:
        assert w.outcomes() == [] and auto_jobs(app) == [] and jobs.handled == 0
    if sender == KNOWN:  # a hand-enqueued attempt for the same draft: the real approval denies it
        decision = w.check(w.enqueue())
        assert not decision.allow and decision.reasons[0] in ("reply_not_approved", "reply_not_current")
        if w.current()["proposal"]["status"] == "proposed" and case != "classifier_version":
            assert decision.reasons == ["reply_not_approved"]


# --- AUTO-07 -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("run", ["sequential", "concurrent", "timeout", "denied"])
def test_auto_07_idempotent_and_never_retried(world: World, app: FastAPI, run: str) -> None:
    w = world
    w.enable()
    w.to_agent()
    w.propose()
    first = w.approve(key="apv-replay-0001")
    replay = w.approve(key="apv-replay-0001")
    assert (first.status_code, replay.status_code) == (201, 200)
    assert replay.json()["approval_id"] == first.json()["approval_id"]
    assert w.approve(key="apv-replay-0001", reason="A different reason").status_code == 409
    fake = FakeTransport(timeout=run == "timeout")
    if run == "sequential":
        job = uuid.uuid4()
        results = [w.run_job(fake, job_id=job), w.run_job(fake, job_id=job), w.run_job(fake)]
        assert [r["outcome"] for r in results] == ["accepted", "skipped", "skipped"]
        assert results[2]["codes"] == ["draft_already_attempted"]
        assert len([o for o in w.outcomes() if o.job_id == job]) == 1  # a replayed job writes nothing new
    elif run == "concurrent":
        barrier, results = threading.Barrier(2), []
        errors: list[BaseException] = []

        def race() -> None:
            try:
                barrier.wait(timeout=10)
                results.append(w.run_job(fake, job_id=uuid.uuid4()))
            except BaseException as exc:  # noqa: BLE001  # recorded and asserted below
                errors.append(exc)

        racers = [threading.Thread(target=race) for _ in range(2)]
        for t in racers:
            t.start()
        for t in racers:
            t.join(timeout=30)
        assert errors == [] and len(results) == 2  # the loser never raises
        outcomes = sorted(r["outcome"] for r in results)
        assert outcomes[0] == "accepted" or outcomes[1] == "accepted", outcomes
        assert {o for o in outcomes if o != "accepted"} <= {"skipped", "conflict", "denied"}
    elif run == "timeout":
        assert w.run_job(fake)["outcome"] == "indeterminate"
        assert w.run_job(fake)["codes"] == ["draft_already_attempted"]
    else:
        denied = w.run_job(fake, fence_settings=lambda s: s)  # the worker's real settings: the live gate is closed
        assert denied["outcome"] == "denied" and denied["codes"][0].startswith("live_gate_")
        assert w.run_job(fake)["codes"] == ["draft_already_attempted"]  # never re-enqueued
    assert len(w.attempts()) == 1
    assert len(fake.calls) == (0 if run == "denied" else 1)


def test_auto_07_one_attempt_per_inbound_message(world: World, app: FastAPI, client: TestClient, jobs: Jobs) -> None:
    """A regenerated draft of an inbound message that was already answered is a new row with a new id. Neither the
    policy job nor a human approval may dispatch it: one attempt per inbound message, ever (ADR-035)."""
    w = world
    w.enable(threshold="policy_low_risk", max_auto_per_thread_24h=2, max_auto_per_org_24h=2)  # room for a second
    w.to_agent()
    first = w.propose()
    jobs.mode = "fake"
    drain(app)
    (attempt,) = w.attempts()
    assert attempt.state == "accepted" and jobs.transport.calls == [attempt.id]
    republish(app, w.org, w.offer)  # changed inputs: generate() appends v2 for the same inbound message
    second = w.propose()
    assert second != first and w.current()["version"] == 2
    assert "inbound_already_attempted" in w.current()["approval"]["codes"]
    drain(app)  # v2's `.proposed` job
    (outcome,) = w.outcomes()
    assert (outcome.outcome, outcome.codes) == ("skipped", ["inbound_already_attempted"])
    assert w.receipts() == [] and w.attempts() == [] and jobs.transport.calls == [attempt.id]
    refused = w.approve()  # a human cannot approve it either
    assert refused.status_code == 409 and refused.json()["error"]["message"] == "inbound_already_attempted"
    # The fence's approval refuses a hand-enqueued attempt for v2 as well (and so would a v1/v2 race).
    decision = w.check(w.enqueue())
    assert not decision.allow and decision.reasons == ["reply_not_approved"]
    assert "inbound_already_attempted" in w.status().codes
    with db(app) as session:
        total = session.scalar(
            select(func.count()).select_from(DispatchAttempt).where(DispatchAttempt.state != "denied")
        )
    assert total == 1 and len(jobs.transport.calls) == 1


def test_auto_07_an_approval_whose_job_died_before_any_attempt_can_be_approved_again(
    world: World, app: FastAPI, jobs: Jobs
) -> None:
    """The approval's job (never retried) died before `fence.enqueue`: no attempt exists and the receipt is still
    valid. Re-approval is refused while the job is pending, then allowed (a new seq and job) once it is dead."""
    w = world
    approved_world(w)
    pending = w.approve()
    assert pending.status_code == 409 and pending.json()["error"]["message"] == "already_approved"
    with db(app) as session:  # what the runner does to an exhausted, lease-expired job (max_attempts=1)
        session.execute(
            text(
                "UPDATE jobs SET status = 'dead', last_error_class = 'lease_expired', finished_at = now(),"
                " updated_at = now() WHERE job_type = 'conversation.auto_reply'"
            )
        )
        session.commit()
    assert w.attempts() == [] and w.status().codes == []
    again = w.approve()
    assert again.status_code == 201 and again.json()["seq"] == 2
    assert auto_jobs(app) == [
        (f"auto_reply.{w.proposal}.approval-1", "dead"),
        (f"auto_reply.{w.proposal}.approval-2", "pending"),
    ]
    jobs.mode = "fake"
    drain(app)
    (attempt,) = w.attempts()
    assert attempt.state == "accepted" and jobs.transport.calls == [attempt.id]
    done = w.approve()
    assert done.status_code == 409 and done.json()["error"]["message"] == "draft_already_attempted"


# --- AUTO-08 -------------------------------------------------------------------------------------------------------


def test_auto_08_takeover_races(world: World, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world
    approved_world(w)
    approved_at = w.generation()
    # (a) A takeover after approval, before the job: skipped, zero calls.
    assert w.command("takeover", "operator_takeover").status_code == 200
    fake = FakeTransport()
    skipped = w.run_job(fake)
    assert skipped == {"outcome": "skipped", "codes": ["conversation_not_agent_owned"]} and fake.calls == []
    # (c) Re-release: generation N+2; the old receipt is stale. No attempt exists, so a human may re-approve.
    assert w.command("release_to_agent", "agent_release_approved").status_code == 200
    assert w.generation() == approved_at + 2
    assert "owner_generation_changed" in w.current()["approval"]["codes"]
    stale = w.approve(generation=approved_at)
    assert stale.status_code == 409 and stale.json()["error"]["message"] == "owner_generation_changed"
    again = w.approve()
    assert again.status_code == 201 and again.json()["seq"] == 2
    assert w.run_job(fake)["outcome"] == "accepted" and len(fake.calls) == 1
    dead_end = w.approve()  # once any attempt exists, the draft is done (documented dead end)
    assert dead_end.status_code == 409 and dead_end.json()["error"]["message"] == "draft_already_attempted"
    # A takeover and another re-release after the dispatch (a new generation): re-running the job never makes a
    # second attempt for this draft, whatever the generation (plan §14: a generation-scoped attempt key).
    assert w.command("takeover", "operator_takeover").status_code == 200
    assert w.command("release_to_agent", "agent_release_approved").status_code == 200
    rerun = w.run_job(fake)
    assert rerun["outcome"] == "skipped" and rerun["codes"] == ["draft_already_attempted"]
    assert len(w.attempts()) == 1 and len(fake.calls) == 1


def test_auto_08_takeover_after_enqueue_cancels_the_attempt(
    world: World, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    approved_world(w)
    generation = w.generation()
    real = fence.final_check

    def takeover_first(*args: Any, **kwargs: Any) -> fence.Decision:  # (b) the takeover lands between the two
        assert w.command("takeover", "operator_takeover").status_code == 200
        return real(*args, **kwargs)

    monkeypatch.setattr(fence, "final_check", takeover_first)
    fake = FakeTransport()
    result = w.run_job(fake)
    monkeypatch.setattr(fence, "final_check", real)
    assert result == {"outcome": "denied", "codes": ["attempt_canceled"]} and fake.calls == []
    (attempt,) = w.attempts()
    assert (attempt.state, attempt.deny_reason) == ("canceled", "owner_changed")
    with db(app) as session:
        recheck = fence.final_check(
            session,
            org=w.org.id,
            attempt_id=attempt.id,
            expected_generation=generation,
            settings=fence_live(app),
            now=app.state.clock.now(),
        )
    assert recheck.reasons == ["attempt_canceled"]


def race_takeover(app: FastAPI, w: World, fake: FakeTransport, i: int) -> dict[str, Any]:
    """One job and one owner takeover released together."""
    revision = w.state()["revision"]
    result: dict[str, Any] = {}
    barrier = threading.Barrier(2)

    def job() -> None:
        barrier.wait(timeout=10)
        result["job"] = w.run_job(fake)

    def takeover() -> None:
        local = TestClient(app, raise_server_exceptions=False)
        csrf = logged_in(local, "owner@r.example")
        barrier.wait(timeout=10)
        body = {
            "command": "takeover",
            "expected_revision": revision,
            "reason": "operator_takeover",
            "idempotency_key": f"own-race-{i:04d}-{uuid.uuid4().hex[:6]}",
        }
        result["takeover"] = local.post(
            f"{API}/threads/{w.thread}/ownership", json=body, headers=mutation_headers(csrf)
        ).status_code

    racers = [threading.Thread(target=job), threading.Thread(target=takeover)]
    for t in racers:
        t.start()
    for t in racers:
        t.join(timeout=60)
    return result


def test_auto_08_concurrent_takeover_against_final_check(world: World, app: FastAPI) -> None:
    """(d) Twenty rounds: each new draft is either denied or submitted before the takeover; never two submits."""
    w = world
    w.enable()
    fake = FakeTransport()
    for i in range(20):
        if i:
            w.message = w.say(f"Busy right now, maybe next month ({i})", minutes_ago=1.9 - i * 0.05)
        w.to_agent()
        w.propose()
        assert w.approve().status_code == 201
        result = race_takeover(app, w, fake, i)
        assert result["takeover"] == 200
        attempts = w.attempts()
        assert len(attempts) <= 1
        if result["job"]["outcome"] == "accepted":
            (attempt,) = attempts
            shown = {a["id"]: a for a in w.state()["attempts"]}[str(attempt.id)]
            assert shown["submitted_before_takeover"] is True
        else:
            assert result["job"]["outcome"] in ("skipped", "denied"), result
    with db(app) as session:
        live_attempts = session.scalar(
            text("SELECT count(*) FROM dispatch_attempts WHERE state IN ('submitting', 'accepted', 'indeterminate')")
        )
    assert len(fake.calls) == live_attempts  # one call per submitted draft, never two for one draft
    assert len(set(fake.calls)) == len(fake.calls)


# --- AUTO-09 -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("disable", ["before_the_lock", "after_the_lock"])
def test_auto_09_disable_is_linearized(
    world: World, app: FastAPI, monkeypatch: pytest.MonkeyPatch, disable: str
) -> None:
    w = world
    approved_world(w)
    entered, committed, paused, go = threading.Event(), threading.Event(), threading.Event(), threading.Event()
    real_lock, real_status, real_cancel = autoreply.lock_control, autoreply.status, autoreply.cancel_queued
    locked = threading.local()

    def lock(session: Any, org: uuid.UUID, *, shared: bool) -> None:
        if shared and disable == "before_the_lock" and not entered.is_set():
            entered.set()
            assert committed.wait(timeout=10)  # (i) the disable commits while the fence waits for the lock
        real_lock(session, org, shared=shared)
        locked.held = shared

    def status(*args: Any, **kwargs: Any) -> autoreply.Status:
        found = real_status(*args, **kwargs)
        if disable == "after_the_lock" and getattr(locked, "held", False) and not paused.is_set():
            paused.set()  # (ii) the fence holds the SHARE lock and has read everything
            assert go.wait(timeout=10)
        return found

    def cancel(*args: Any, **kwargs: Any) -> int:
        committed.set()  # transaction 1 (the disabled control) has committed
        return real_cancel(*args, **kwargs)

    monkeypatch.setattr(autoreply, "lock_control", lock)
    monkeypatch.setattr(autoreply, "status", status)
    monkeypatch.setattr(autoreply, "cancel_queued", cancel)
    fake = FakeTransport()
    out: dict[str, Any] = {}

    def job() -> None:
        out["job"] = w.run_job(fake)

    def stop() -> None:
        with db(app) as session:
            session.execute(text("SET statement_timeout = '5s'"))  # a deadlock would fail here, not hang
            try:
                out["disable"] = autoreply.set_control(
                    session,
                    actor=w.actor(w.operator2),
                    clock=app.state.clock,
                    settings=app.state.settings,
                    command="disable",
                    threshold=None,
                    intents=[],
                    max_auto_per_thread_24h=None,
                    max_auto_per_org_24h=None,
                    expires_in_days=None,
                    expected_seq=1,
                    reason="Stop now",
                    idempotency_key=f"ctl-stop-{uuid.uuid4().hex[:8]}",
                )
            finally:
                session.rollback()
                session.execute(text("RESET statement_timeout"))
                session.commit()

    runner, stopper = threading.Thread(target=job), threading.Thread(target=stop)
    runner.start()
    if disable == "before_the_lock":
        assert entered.wait(timeout=10)
        stopper.start()
    else:
        assert paused.wait(timeout=10)
        stopper.start()
        with db(app) as session:  # the disable must still be waiting for the fence's SHARE lock
            waiting = 0
            for _ in range(50):
                waiting = int(
                    session.scalar(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"))
                    or 0
                )
                session.rollback()
                if waiting:
                    break
                threading.Event().wait(0.1)
        assert waiting == 1
        assert not committed.is_set()
        go.set()
    runner.join(timeout=30)
    stopper.join(timeout=30)
    row, created, canceled = out["disable"]
    assert created and row.decision == "disabled" and canceled == 0
    (attempt,) = w.attempts()
    if disable == "before_the_lock":
        assert out["job"] == {"outcome": "denied", "codes": ["reply_not_approved"]} and fake.calls == []
        assert attempt.state == "denied"
    else:  # the fence point committed first: submitted before the disable, shown as such, never recalled
        assert out["job"]["outcome"] == "accepted" and fake.calls == [attempt.id]
        shown = {a["id"]: a for a in w.state()["attempts"]}[str(attempt.id)]
        assert shown["submitted_before_disable"] is True and shown["submitted_before_takeover"] is False
    assert w.state()["auto_replies"] == "disabled"


def test_auto_09_disable_cancels_queued_and_a_crash_between_the_transactions_still_denies(
    world: World, app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    approved_world(w)
    queued = w.enqueue(key=f"auto_reply.{w.proposal}")  # an orchestrator-keyed attempt that has not been checked
    other = w.enqueue()  # a non-P6.5 key is not this switch's to cancel (the fence still denies it)
    stopped = w.control("disable", client=client, csrf=w.operator)
    assert stopped.status_code == 200 and stopped.json()["canceled_attempts"] == 1
    with db(app) as session:
        canceled = session.get(DispatchAttempt, queued)
        kept = session.get(DispatchAttempt, other)
    assert canceled is not None and (canceled.state, canceled.deny_reason) == ("canceled", "auto_reply_disabled")
    assert kept is not None and kept.state == "queued"
    assert w.check(other).reasons == ["reply_not_approved"]
    # Re-enable: a new control id, so the earlier receipt never revives.
    w.enable()
    assert "control_changed" in w.status().codes
    # A crash between transaction 1 and transaction 2 leaves a queued attempt; the fence still denies it.
    assert w.approve().status_code == 409  # an attempt exists for this draft
    w.message = w.say("Busy right now, maybe next month", minutes_ago=1)
    w.propose()
    assert w.approve().status_code == 201
    late = w.enqueue(key=f"auto_reply.{w.proposal}")

    def crash(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("worker killed between the two transactions")

    monkeypatch.setattr(autoreply, "cancel_queued", crash)
    assert w.control("disable", client=client, csrf=w.operator).status_code == 500
    assert client.get(f"{API}/auto-replies").json()["control"]["decision"] == "disabled"  # transaction 1 committed
    with db(app) as session:
        still = session.get(DispatchAttempt, late)
    assert still is not None and still.state == "queued"
    decision = w.check(late)
    assert not decision.allow and decision.reasons == ["reply_not_approved"]
    assert "control_disabled" in w.status().codes


def test_auto_09_kill_switches(world: World, app: FastAPI, client: TestClient) -> None:
    w = world
    approved_world(w)
    killed = w.check(w.enqueue(), fence_live(app, outreach_kill_switch=True))
    assert not killed.allow
    assert "eligibility_kill_switch_engaged" in killed.reasons and "kill_switch_engaged" in killed.reasons
    other = Org(app, "Other Auto Org", prefix="s")  # another organization's stop leaves this one untouched
    stranger = TestClient(app, raise_server_exceptions=False)
    stranger_csrf = logged_in(stranger, "owner@s.example")
    assert w.control("disable", client=stranger, csrf=stranger_csrf).status_code == 200
    assert stranger.get(f"{API}/auto-replies").json()["control"]["decision"] == "disabled"
    assert client.get(f"{API}/auto-replies").json()["state"] == "simulation_only"
    assert w.status().codes == []
    w.advance(timedelta(days=7, minutes=1))  # the control expired (7-day default); sessions log in again
    assert "control_expired" in w.status().codes
    view = client.get(f"{API}/auto-replies").json()
    assert view["state"] == "disabled" and "control_expired" in view["codes"]
    assert w.check(w.enqueue()).reasons == ["reply_not_approved"]
    assert other.id != w.org.id


# --- AUTO-10 -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "intents"),
    [
        ("STOP", ("defer",)),
        ("STOP. But we were interested in a demo", ("request_demo", "interested")),
        ("Bas karein, humein message na karein", ("defer",)),
        ("STOP کر دیں یہ messages، شکریہ", ("defer",)),
    ],
    ids=["stop", "stop_then_demo", "roman_urdu", "urdu_script"],
)
def test_auto_10_opt_out_never_auto(
    app: FastAPI, client: TestClient, org: Org, operator: str, jobs: Jobs, body: str, intents: tuple[str, ...]
) -> None:
    w = World(app, client, org, operator, body=body)
    w.enable(intents, threshold="policy_low_risk")
    w.to_agent()
    w.propose()
    p = w.current()
    codes = p["approval"]["codes"]
    assert p["proposal"]["status"] == "abstained" or "not_low_risk:requires_human_review" in codes, (p, codes)
    assert w.approve().status_code == 409
    jobs.mode = "fake"
    drain(app)
    assert w.receipts() == [] and w.attempts() == [] and jobs.transport.calls == []


@pytest.mark.parametrize("later", ["processed", "unprocessed", "suppressed"])
def test_auto_10_a_stop_after_approval_denies(world: World, app: FastAPI, client: TestClient, later: str) -> None:
    w = world
    approved_world(w)
    if later == "suppressed":
        assert suppress(client, w.operator, w.contact).status_code == 201
    else:
        w.say("STOP", minutes_ago=1, process=later == "processed")  # unprocessed: still waiting in the P5.2 inbox
    before = side_effects(app) | {"intents": count(app, IntentObservationRow), "reviews": count(app, IntentReview)}
    fake = FakeTransport()
    result = w.run_job(fake)
    expected = {
        "processed": "newer_inbound_message",
        "unprocessed": "newer_inbound_unprocessed",
        "suppressed": "eligibility_suppressed",
    }[later]
    assert result["outcome"] == "denied" and expected in result["codes"], result
    assert fake.calls == []
    after = side_effects(app) | {"intents": count(app, IntentObservationRow), "reviews": count(app, IntentReview)}
    assert after == before  # P6.5 writes no suppression, permission or intent row


# --- AUTO-11 -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("change", ["new_inbound", "offer", "rejected", "expired", "composer", "classifier"])
def test_auto_11_stale_or_expired(
    world: World, app: FastAPI, client: TestClient, org: Org, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    w = world
    w.enable()
    w.to_agent()
    w.propose()
    assert w.approve(digest="f" * 64).json()["error"]["message"] == "content_changed"
    assert w.approve().status_code == 201
    if change == "new_inbound":
        w.say("Busy right now, maybe next month", minutes_ago=1)
    elif change == "offer":  # the offer the draft is bound to publishes a changed revision: the draft is stale
        republish(app, org, w.offer)
    elif change == "rejected":
        rejected = client.post(
            f"{API}/messages/{w.message}/reply-proposals/{w.proposal}/reject",
            json={"reason": "Wrong tone for this school"},
            headers=mutation_headers(w.operator),
        )
        assert rejected.status_code == 201
    elif change == "expired":
        w.advance(timedelta(hours=24, minutes=1))
    elif change == "composer":
        monkeypatch.setattr(composer, "COMPOSER_VERSION", "reply-rules-9.9")
    else:
        monkeypatch.setattr(classifier, "CLASSIFIER_VERSION", "intent-rules-9.9")
    codes = w.status().codes
    expected = {
        "new_inbound": [],
        "offer": ["not_low_risk:not_current"],
        "rejected": ["not_low_risk:not_current"],
        "expired": ["approval_expired"],
        "composer": ["policy_version_changed"],
        "classifier": ["policy_version_changed"],
    }[change]
    assert set(expected) <= set(codes), codes
    # The job itself, before any other attempt exists for the draft: it stops for this change's own reason.
    fake = FakeTransport()
    result = w.run_job(fake)
    outcome, code = {
        "new_inbound": ("denied", "newer_inbound_message"),  # the receipt is still valid; the fence refuses
        "offer": ("skipped", "not_low_risk:not_current"),
        "rejected": ("skipped", "not_low_risk:not_current"),
        "expired": ("skipped", "approval_expired"),
        "composer": ("skipped", "policy_version_changed"),
        "classifier": ("skipped", "policy_version_changed"),
    }[change]
    assert result["outcome"] == outcome and code in result["codes"], result
    assert fake.calls == []
    made = [(a.state, a.deny_reason) for a in w.attempts() if a.idempotency_key.startswith("auto_reply.")]
    assert made == ([("denied", "newer_inbound_message")] if change == "new_inbound" else [])
    # A hand-enqueued attempt for the same draft: the fence refuses it too.
    decision = w.check(w.enqueue())
    fence_reason = {
        "new_inbound": "newer_inbound_message",
        "offer": "reply_not_current",
        "rejected": "reply_not_current",
        "expired": "reply_not_approved",
    }.get(change)
    assert not decision.allow
    if fence_reason:
        assert decision.reasons == [fence_reason], decision.reasons
    else:  # a version bump also changes the draft's input digest: stale before the approval is even read
        assert decision.reasons[0] in ("reply_not_current", "reply_not_approved")
    assert w.run_job(fake)["codes"] == ["draft_already_attempted"] and fake.calls == []


def test_auto_11_a_policy_receipt_expires_after_15_minutes(world: World, app: FastAPI) -> None:
    w = world
    w.enable(threshold="policy_low_risk")
    w.to_agent()
    w.propose()
    with db(app) as session:
        proposal = session.get(ReplyProposalRow, uuid.UUID(w.proposal))
        owner = session.scalar(select(ConversationOwner).where(ConversationOwner.thread_id == uuid.UUID(w.thread)))
        assert proposal is not None and owner is not None
        granted = autoreply.grant_policy(session, w.org.id, proposal, owner, load_settings(), app.state.clock.now())
    assert isinstance(granted, ReplyApproval) and granted.kind == "policy"
    app.state.clock.advance(timedelta(minutes=16))
    assert "approval_expired" in w.status().codes
    fake = FakeTransport()
    result = w.run_job(fake)
    assert result["outcome"] == "skipped" and "approval_expired" in result["codes"] and fake.calls == []
    assert len(w.receipts()) == 1  # an expired policy receipt is not silently renewed


# --- AUTO-12 -------------------------------------------------------------------------------------------------------


def test_auto_12_cross_org_and_binding(world: World, app: FastAPI, client: TestClient, org: Org) -> None:
    w = world
    approved_world(w)
    other = Org(app, "Foreign Auto Org", prefix="s")
    stranger = TestClient(app, raise_server_exceptions=False)
    stranger_csrf = logged_in(stranger, "owner@s.example")
    assert w.approve(client=stranger, csrf=stranger_csrf).status_code == 404
    assert stranger.get(f"{API}/auto-replies").json()["control"] is None  # A's control is not visible
    assert w.control("enable", client=stranger, csrf=stranger_csrf, intents=["objection"]).status_code == 200
    mine = client.get(f"{API}/auto-replies").json()["control"]
    assert (mine["seq"], mine["intents"]) == (1, ["defer"])
    before = tables(app)
    assert w.run_job(org=other.id) == {"outcome": "not_found", "codes": []}  # B's job with A's proposal id
    assert tables(app) == before
    second = add_contact(client, w.operator, w.account, "+920000000202").json()["id"]
    for kind, attempt in (("contact", w.enqueue(contact=second)), ("purpose", w.enqueue(purpose="utility"))):
        assert "binding_mismatch" in w.status(attempt).codes, kind
        decision = w.check(attempt)
        assert not decision.allow and decision.reasons == ["reply_not_approved"], kind
    # Another connection: the attempt row itself cannot name one (org-scoped FK); the check still refuses it.
    with db(app) as session:
        proposal = session.get(ReplyProposalRow, uuid.UUID(w.proposal))
        assert proposal is not None
        forged = DispatchAttempt(
            id=uuid.uuid4(),
            organization_id=org.id,
            thread_id=uuid.UUID(w.thread),
            reply_proposal_id=proposal.id,
            contact_id=uuid.UUID(w.contact),
            provider_connection_id=uuid.uuid4(),
            purpose="service_reply",
            owner_generation=0,
            transport="simulation",
            state="queued",
            trace_id="t",
            idempotency_key="k" * 8,
            created_at=app.state.clock.now(),
            updated_at=app.state.clock.now(),
            version=1,
        )
        found = autoreply.status(
            session, org.id, proposal, owner=None, attempt=forged, settings=fence_live(app), now=app.state.clock.now()
        )
    assert "binding_mismatch" in found.codes


# --- AUTO-13 -------------------------------------------------------------------------------------------------------


def test_auto_13_stranded_submitting_is_terminal(world: World, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world
    approved_world(w)
    real = fence.submit

    def crash(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("worker killed after the fence point, before the claim")

    monkeypatch.setattr(fence, "submit", crash)
    fake = FakeTransport()
    with pytest.raises(RuntimeError):
        w.run_job(fake)
    monkeypatch.setattr(fence, "submit", real)
    (attempt,) = w.attempts()
    assert attempt.state == "submitting" and fake.calls == []
    assert [o.outcome for o in w.outcomes()] == ["stranded"]
    assert w.run_job(fake) == {"outcome": "skipped", "codes": ["draft_already_attempted"]} and fake.calls == []
    shown = {a["id"]: a for a in w.state()["attempts"]}
    assert shown[str(attempt.id)]["state"] == "submitting"  # visible: a live state blocks the draft for good
    refused = w.approve()
    assert refused.status_code == 409 and refused.json()["error"]["message"] == "draft_already_attempted"


def test_auto_13_a_lost_submit_claim_is_terminal_and_never_raised(
    world: World, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If another runner wins the submit claim, the job records `conflict` and returns; it never re-raises (which
    would only dead-letter the job) and never calls the transport (plan §14: re-raising `Conflict` survived)."""
    w = world
    approved_world(w)

    def lost(*args: Any, **kwargs: Any) -> str:
        raise Conflict("only an attempt that passed the final check can be submitted, and only once")

    monkeypatch.setattr(fence, "submit", lost)
    fake = FakeTransport()
    result = w.run_job(fake)
    assert result["outcome"] == "conflict" and result["codes"] == ["submit_claim_lost"] and fake.calls == []
    assert [(o.outcome, o.codes) for o in w.outcomes()] == [("conflict", ["submit_claim_lost"])]
