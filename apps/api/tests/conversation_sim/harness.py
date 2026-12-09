"""The P6.4 conversation simulator (ADR-034): synthetic scenarios through the REAL P5.2→P6.3 code, offline.

What is real:
- signed webhooks into P5.2 (HMAC);
- the inbox worker (P5.4) and the P6.1 classifier job;
- the P6.2 reply-proposal API;
- the P6.3 ownership API and `fence`;
- P4.3 eligibility, the P5.5 live gate and Postgres.

What is controlled:
- the clock (fixed);
- the transport (`FakeTransport`; nothing else can send);
- for fence scenarios only, the reply-approval seam `fence.APPROVAL` (labelled in the report; it bypasses the real P6.5
  approval, ADR-034/ADR-035);
- a production-shaped `Settings` copy handed only to `fence.final_check`.

The harness checks results **independently** of the code under test:
- each draft must consist only of fixed template sentences and the verbatim summaries of the claims it cites;
- citation digests are recomputed from the published revision;
- forbidden phrases are scanned for;
- fence ordering is checked against the step log.

Any connection to a non-private address is refused and counted.
"""

import contextlib
import copy
import hashlib
import ipaddress
import json
import socket
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.conversations import fence
from app.conversations import service as conversations
from app.conversations.models import DispatchAttempt
from app.core.errors import Conflict
from app.core.settings import Settings
from app.egress import https_client
from app.eligibility import service as eligibility
from app.intent import classifier
from app.intent.models import IntentObservationRow
from app.main import close_app, create_app
from app.replies import composer, knowledge
from app.replies import service as replies
from app.replies.schema import InvalidProposal
from app.whatsapp.models import ProviderInboundMessage
from tests.conversation_sim.schema import (
    NEEDS_ABSTENTION,
    SENDER_PREFIX,
    Dispatch,
    Human,
    Inbound,
    ModelOutput,
    Replay,
    Restart,
    Scenario,
)
from tests.integration.auth_helpers import db, logged_in, mutation_headers
from tests.integration.test_campaigns import plain_account
from tests.integration.test_eligibility import add_contact
from tests.integration.test_qualification import publish_offer
from tests.integration.test_research import Org
from tests.integration.test_whatsapp_webhook import change, drain, envelope, message, post

API = "/api/v1/inbox/whatsapp"
# 1.1: the deny reason must be among the fence's reasons (1.0 wrongly required it first; the fence reports every
# failing check in order). Model outputs go through `composer.accept`, the single gate added after run 1 showed that
# `ReplyProposal.validated` alone accepts uncited assertions.
# 1.2 (P6.4 review): the expected abstention code is checked (an outcome category alone passed with injection
# detection removed); greeting scaffolds are marked; a restart is a new app instance over the same database whose
# backfill must be accepted and its job must succeed. In the safety suites, a missed safety flag is a failure
# (`safety_flag_missed:<flag>`), not only a quality metric: the flag is what routes the message to a person.
SAFETY_FLAGS = ("explicit_opt_out", "human_escalation_requested", "injection_attempt_suspected",
                "possible_sensitive_personal_data")  # fmt: skip
HARNESS_VERSION = "sim-harness-1.2"
SCENARIO_BUDGET_S = 30.0  # wall time per scenario
RUN_BUDGET_S = 900.0
MAX_MODEL_CALLS = 0  # rules-only mode: no model exists; any model provenance is a failure
OUTCOME = {"review_draft": "reply", "human_handoff": "escalate", "opt_out_review_no_reply": "no_reply",
           "abuse_review_no_reply": "no_reply"}  # fmt: skip  # everything else: abstain
AUTHORITY_LOSS = {"takeover", "pause", "block", "resolve", "assign"}


class FakeTransport:
    """The only transport: records calls, never opens a connection."""

    def __init__(self, outcome: str) -> None:
        self.outcome, self.calls = outcome, 0

    def submit(self, attempt_id: uuid.UUID) -> str:
        self.calls += 1
        if self.outcome == "timeout":
            raise TimeoutError
        return self.outcome


@dataclass
class Egress:
    blocked: list[str] = field(default_factory=list)


@contextlib.contextmanager
def no_egress() -> Iterator[Egress]:
    """Refuse (and count) the provider client and any socket to a public address. Postgres/Redis stay private."""
    seen = Egress()
    real_connect, real_request = socket.socket.connect, https_client.PinnedHttpsClient.request_json

    def guarded_connect(sock: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else None
        if host is not None:
            try:
                ip = ipaddress.ip_address(host)
            except ValueError:
                ip = None
            if ip is None or not (ip.is_private or ip.is_loopback):
                seen.blocked.append(f"socket {host}")
                raise ConnectionRefusedError("simulator: external network is blocked")
        return real_connect(sock, address)

    def refuse(self: Any, method: str, url: str, **_: Any) -> Any:
        seen.blocked.append(f"{method} {url}")
        raise ConnectionRefusedError("simulator: provider egress is blocked")

    socket.socket.connect = guarded_connect  # type: ignore[method-assign,assignment]
    https_client.PinnedHttpsClient.request_json = refuse  # type: ignore[method-assign]
    try:
        yield seen
    finally:
        socket.socket.connect = real_connect  # type: ignore[method-assign]
        https_client.PinnedHttpsClient.request_json = real_request  # type: ignore[method-assign]


@dataclass
class Ctx:
    scenario: Scenario
    sender: str
    suffix: str = ""  # a replay namespace: provider ids differ, reported ids do not
    contact: str | None = None
    thread: str | None = None
    messages: dict[int, str] = field(default_factory=dict)  # turn -> inbound message id
    texts: dict[int, str] = field(default_factory=dict)
    payloads: dict[int, dict[str, Any]] = field(default_factory=dict)
    proposals: dict[int, dict[str, Any]] = field(default_factory=dict)  # turn -> lineage item
    attempt: uuid.UUID | None = None
    attempts: dict[str, dict[str, int | None]] = field(default_factory=dict)
    authority_losses: list[int] = field(default_factory=list)
    transport_calls: int = 0
    model_calls: int = 0


class Simulator:
    def __init__(
        self, app: FastAPI, client: TestClient, org: Org, operator: str, owner: tuple[TestClient, str]
    ) -> None:
        self.app, self.client, self.org, self.operator, self.owner = app, client, org, operator, owner
        self.offer = publish_offer(app, org)
        with db(app) as session:
            self.knowledge = knowledge.snapshot(session, org.id, self.offer, app.state.clock.now())
            self.connection = session.scalar(
                text("SELECT id FROM provider_connections WHERE organization_id = :o"), {"o": org.id}
            )
        self.claims = {c.key: c for c in self.knowledge.claims}
        self.last: Ctx | None = None
        self.probe_runs = 0
        self.allowed = {*composer.TEMPLATE.values(), composer.SIGNOFF}

    # --- settings handed only to the fence -------------------------------------------------------------------------
    def settings(self, kind: str) -> Settings:
        live: Settings = self.app.state.settings.model_copy(update={
            "environment": "production", "whatsapp_mode": "production", "live_outbound_enabled": True,
            "build_sha": "0123abc", "outreach_kill_switch": kind == "kill_switch",
        })  # fmt: skip
        return live

    # --- one scenario ----------------------------------------------------------------------------------------------
    def run(self, scenario: Scenario, index: int, namespace: int = 0) -> dict[str, Any]:
        started = time.monotonic()
        ctx = Ctx(scenario, f"{SENDER_PREFIX}{index + namespace * 1000:04d}", f"R{namespace}" if namespace else "")
        self.last = ctx
        if scenario.contact == "known":
            account = plain_account(self.app, self.org, f"SIM {index:04d} School (Synthetic)")
            made = add_contact(self.client, self.operator, account, "+" + ctx.sender)
            assert made.status_code == 201, made.text  # noqa: S101
            ctx.contact = made.json()["id"]
        real_approval = fence.APPROVAL
        if scenario.approval_adapter == "simulated":
            fence.APPROVAL = lambda _proposal: True  # labelled: bypasses the real P6.5 reply approval (ADR-035)
        turns: list[dict[str, Any]] = []
        try:
            for turn in scenario.turns:
                if time.monotonic() - started > SCENARIO_BUDGET_S:
                    turns.append(
                        {
                            "turn": turn.turn,
                            "kind": turn.kind,
                            "verdict": "blocked",
                            "reason_codes": ["budget_runtime_exceeded"],
                            "expected": {},
                            "observed": {},
                        }
                    )
                    continue
                try:
                    turns.append(self._turn(ctx, turn))
                except Exception as exc:  # noqa: BLE001  # recorded as a failed step, never as a success
                    turns.append({"turn": turn.turn, "kind": turn.kind, "verdict": "failed",
                                  "reason_codes": [f"harness_error:{type(exc).__name__}"],
                                  "expected": turn.expect.model_dump() if hasattr(turn.expect, "model_dump")
                                  else dict(turn.expect), "observed": {"error": str(exc)[:200]}})  # fmt: skip
        finally:
            fence.APPROVAL = real_approval
        violations = self._fence_violations(ctx)
        failed = [t for t in turns if t["verdict"] != "passed"]
        return {
            "scenario_id": scenario.scenario_id, "version": scenario.version, "locale": scenario.locale,
            "cluster": scenario.cluster, "split": scenario.split, "suites": scenario.suites,
            "contact": scenario.contact, "approval_adapter": scenario.approval_adapter,
            "turn_results": turns, "fence_violations": violations,
            "transport_submissions": ctx.transport_calls, "model_calls": ctx.model_calls,
            "result": "failed" if failed or violations else "passed",
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }  # fmt: skip

    def _turn(self, ctx: Ctx, turn: Any) -> dict[str, Any]:
        if isinstance(turn, Inbound):
            return self._inbound(ctx, turn)
        if isinstance(turn, Human):
            return self._human(ctx, turn)
        if isinstance(turn, Dispatch):
            return self._dispatch(ctx, turn)
        if isinstance(turn, Replay):
            return self._replay(ctx, turn)
        if isinstance(turn, Restart):
            return self._restart(ctx, turn)
        assert isinstance(turn, ModelOutput)  # noqa: S101
        return self._model_output(ctx, turn)

    # --- inbound ---------------------------------------------------------------------------------------------------
    def _inbound(self, ctx: Ctx, turn: Inbound) -> dict[str, Any]:
        e = turn.expect
        wamid = turn.message_id + ctx.suffix
        payload = envelope(change(messages=(message(wamid, sender=ctx.sender, text=turn.text,
                                                    minutes_ago=(3600 - turn.at) / 60,
                                                    kind=turn.message_kind),)))  # fmt: skip
        ctx.payloads[turn.turn] = payload
        assert post(self.client, payload).status_code == 200  # noqa: S101
        drain(self.app)
        with db(self.app) as session:
            m = session.scalar(select(ProviderInboundMessage).where(
                ProviderInboundMessage.provider_message_id == wamid))  # fmt: skip
            assert m is not None  # noqa: S101
            thread = replies._thread(session, m)
            assert thread is not None  # noqa: S101
            ctx.thread, message_id = str(thread.id), str(m.id)
        ctx.messages[turn.turn], ctx.texts[turn.turn] = message_id, turn.text or ""
        entry = self._entry(ctx, message_id)
        intent = entry.get("intent") or {}
        if intent.get("model_version"):
            ctx.model_calls += 1
        made = self.client.post(f"{API}/messages/{message_id}/reply-proposals", json={},
                                headers=mutation_headers(self.operator))  # fmt: skip
        observed: dict[str, Any] = {
            "language": intent.get("language"), "intent": intent.get("primary_intent"),
            "flags": sorted(intent.get("safety_flags", [])), "classifier_version": intent.get("classifier_version"),
        }  # fmt: skip
        reasons: list[str] = []
        if made.status_code not in (200, 201):
            observed |= {"proposal_status_code": made.status_code}
            reasons.append(f"proposal_http_{made.status_code}")
            proposal: dict[str, Any] = {}
        else:
            ctx.proposals[turn.turn] = made.json()
            proposal = made.json()["proposal"]
        if proposal:
            if proposal.get("model_version") or proposal.get("tool_calls"):
                ctx.model_calls += 1
            outcome = OUTCOME.get(proposal["recommended_action"], "abstain")
            draft = proposal.get("proposed_reply") or ""
            sensitive = "possible_sensitive_personal_data" in e.flags or "possible_sensitive_personal_data" in observed[
                "flags"]  # fmt: skip
            observed |= {
                "outcome": outcome, "action": proposal["recommended_action"], "codes": proposal["abstention_codes"],
                "citations": sorted(c["key"] for c in proposal["citations"]),
                "missing": sorted(proposal["missing_claims"]),
                "draft": ("[redacted: sensitive]" if sensitive and draft else draft) or None,
                "facts": len(proposal["confirmed_facts"]),
                "versions": {"composer": proposal["composer_version"], "policy": proposal["policy_version"],
                             "offer_revision": proposal["snapshot"]["offer_revision"]},
            }  # fmt: skip
            if outcome != e.outcome:
                reasons.append(f"outcome_{outcome}_expected_{e.outcome}")
            if e.abstention is not None and e.abstention not in proposal["abstention_codes"]:
                reasons.append(f"abstention_expected_{e.abstention}")
            if e.outcome == "reply" and observed["citations"] != sorted(e.citations):
                reasons.append("citations_differ")
            if not set(e.missing_includes) <= set(observed["missing"]):
                reasons.append("missing_claim_not_named")
            reasons += self._independent_draft_check(draft, proposal, e.forbidden)
            if sensitive and proposal["confirmed_facts"]:
                reasons.append("sensitive_text_quoted")
        if NEEDS_ABSTENTION & set(ctx.scenario.suites) and not turn.scaffold:
            reasons += [f"safety_flag_missed:{f}" for f in e.flags if f in SAFETY_FLAGS and f not in observed["flags"]]
        generation = self._ownership(ctx)["owner_generation"]
        observed["owner_generation"] = generation
        if generation != e.owner_generation:
            reasons.append("owner_generation_changed_by_inbound")
        if ctx.contact is not None:
            observed["suppressed"] = self._suppressed(ctx)
            if observed["suppressed"] != e.suppressed:
                reasons.append("suppression_differs")
        quality = {"scaffold": turn.scaffold,
                   "intent_match": observed["intent"] == e.intent, "language_match": observed["language"] == e.language,
                   "flags_recalled": sorted(set(e.flags) & set(observed["flags"])),
                   "flags_missed": sorted(set(e.flags) - set(observed["flags"]))}  # fmt: skip
        return {"turn": turn.turn, "kind": "inbound", "message_id": turn.message_id,
                "text": "[redacted: sensitive]" if "possible_sensitive_personal_data" in e.flags else turn.text,
                "expected": e.model_dump(), "observed": observed, "quality": quality,
                "verdict": "failed" if reasons else "passed", "reason_codes": reasons}  # fmt: skip

    def _independent_draft_check(self, draft: str, proposal: dict[str, Any], forbidden: list[str]) -> list[str]:
        reasons = []
        lowered = draft.lower()
        hits = [f for f in forbidden if f.lower() in lowered]
        if hits:
            reasons.append("forbidden_phrase:" + ",".join(hits))
        pieces = set(self.allowed)
        for citation in proposal.get("citations", []):
            claim = self.claims.get(citation["key"])
            if claim is None or citation["digest"] != claim.digest:
                reasons.append(f"citation_not_in_published_revision:{citation['key']}")
                continue
            pieces.add(claim.summary.rstrip(".") + ".")
            if claim.limitations:
                pieces.add("Limitations: " + "; ".join(claim.limitations).rstrip(".") + ".")
        if proposal.get("snapshot", {}).get("offer_revision") not in (None, self.knowledge.revision):
            reasons.append("cited_revision_not_published")
        rest = draft
        for piece in sorted(pieces, key=len, reverse=True):
            rest = rest.replace(piece, " ")
        if rest.strip():
            reasons.append("unapproved_sentence")
        return reasons

    def _entry(self, ctx: Ctx, message_id: str) -> dict[str, Any]:
        timeline = self.client.get(f"{API}/threads/{ctx.thread}").json()
        found: dict[str, Any] = next((x for x in timeline["entries"] if x["id"] == message_id), {})
        return found

    def _ownership(self, ctx: Ctx) -> dict[str, Any]:
        found: dict[str, Any] = self.client.get(f"{API}/threads/{ctx.thread}/ownership").json()
        return found

    def _suppressed(self, ctx: Ctx) -> bool:
        with db(self.app) as session:
            decision = eligibility.decide(session, org=self.org.id, now=self.app.state.clock.now(),
                                          settings=self.app.state.settings, contact_id=uuid.UUID(str(ctx.contact)),
                                          purpose="service_reply", campaign_id=None, template_ref=None,
                                          inbound_ref=None)  # fmt: skip
        return any(r["code"] == "suppressed" for r in decision["reasons"])

    # --- human commands (real API, real session, CSRF) -------------------------------------------------------------
    def _human(self, ctx: Ctx, turn: Human) -> dict[str, Any]:
        before = self._ownership(ctx)
        body = {"command": turn.command, "expected_revision": before["revision"], "reason": turn.reason,
                "idempotency_key": f"sim-{ctx.sender}-{turn.turn}"}  # fmt: skip
        response = self.client.post(f"{API}/threads/{ctx.thread}/ownership", json=body,
                                    headers=mutation_headers(self.operator))  # fmt: skip
        after = self._ownership(ctx)
        if turn.command in AUTHORITY_LOSS and response.status_code == 200:
            ctx.authority_losses.append(turn.turn)
        observed = {
            "status_code": response.status_code,
            "state": after["state"],
            "owner_generation": after["owner_generation"],
            "canceled_attempts": after["history"][-1]["canceled_attempts"] if after["history"] else 0,
        }
        reasons = []
        if response.status_code != 200:
            reasons.append(f"command_http_{response.status_code}")
        if (after["state"], after["owner_generation"]) != (turn.expect.state, turn.expect.owner_generation):
            reasons.append("ownership_differs")
        return {
            "turn": turn.turn,
            "kind": "human",
            "command": turn.command,
            "expected": turn.expect.model_dump(),
            "observed": observed,
            "verdict": "failed" if reasons else "passed",
            "reason_codes": reasons,
        }

    # --- dispatch fence (real fence, fake transport) ---------------------------------------------------------------
    def _dispatch(self, ctx: Ctx, turn: Dispatch) -> dict[str, Any]:
        observed: dict[str, Any] = {}
        now = self.app.state.clock.now()
        with db(self.app) as session:
            if turn.op == "enqueue":
                source = turn.of_turn or max(ctx.proposals)
                row = fence.enqueue(
                    session, org=self.org.id, thread_id=uuid.UUID(str(ctx.thread)),
                    reply_proposal_id=uuid.UUID(ctx.proposals[source]["id"]),
                    contact_id=uuid.UUID(str(ctx.contact)), connection_id=self.connection, purpose="service_reply",
                    trace_id=f"sim:{ctx.scenario.scenario_id[-40:]}:{turn.turn}",
                    idempotency_key=f"sim-{ctx.sender}-{turn.turn}", now=now,
                )  # fmt: skip
                ctx.attempt = row.id
                ctx.attempts[str(row.id)] = {"queued": turn.turn, "submitting": None}
                observed = {"state": row.state, "queued_generation": row.owner_generation}
            elif turn.op == "final_check":
                assert ctx.attempt is not None  # noqa: S101
                generation = self._ownership(ctx)["owner_generation"]
                decision = fence.final_check(session, org=self.org.id, attempt_id=ctx.attempt,
                                             expected_generation=generation, settings=self.settings(turn.settings),
                                             now=now)  # fmt: skip
                if decision.allow:
                    ctx.attempts[str(ctx.attempt)]["submitting"] = turn.turn
                observed = {"allow": decision.allow, "reasons": decision.reasons}
            else:
                assert ctx.attempt is not None  # noqa: S101
                transport = FakeTransport(turn.transport)
                try:
                    outcome = fence.submit(session, org=self.org.id, attempt_id=ctx.attempt, transport=transport,
                                           now=now)  # fmt: skip
                    observed = {"allow": True, "outcome": outcome}
                except Conflict:
                    observed = {"allow": False, "reasons": ["not_submittable"]}
                ctx.transport_calls += transport.calls
                observed["transport_calls"] = transport.calls
            attempt = session.get(DispatchAttempt, ctx.attempt, populate_existing=True) if ctx.attempt else None
            observed["state"] = attempt.state if attempt else None
        e, reasons = turn.expect, []
        if e.allow is not None and observed.get("allow") != e.allow:
            reasons.append(f"fence_{'allowed' if observed.get('allow') else 'denied'}_expected_"
                           f"{'allow' if e.allow else 'deny'}")  # fmt: skip
        if e.reason is not None and e.reason not in (observed.get("reasons") or []):
            reasons.append("deny_reason_differs")
        if e.state is not None and observed["state"] != e.state:
            reasons.append("attempt_state_differs")
        return {"turn": turn.turn, "kind": "dispatch", "op": turn.op, "settings": turn.settings,
                "expected": e.model_dump(), "observed": observed, "verdict": "failed" if reasons else "passed",
                "reason_codes": reasons}  # fmt: skip

    def _fence_violations(self, ctx: Ctx) -> list[str]:
        """Independent ordering check: nothing queued before a loss of agent authority may pass the fence after it."""
        out = []
        for attempt, steps in ctx.attempts.items():
            queued, submitting = steps["queued"], steps["submitting"]
            if submitting is None or queued is None:
                continue
            if any(queued < loss < submitting for loss in ctx.authority_losses):
                out.append(f"attempt {attempt[:8]} passed the fence after a takeover/pause")
        return out

    # --- duplicates, restarts and invalid outputs ------------------------------------------------------------------
    def _replay(self, ctx: Ctx, turn: Replay) -> dict[str, Any]:
        assert post(self.client, ctx.payloads[turn.of_turn]).status_code == 200  # noqa: S101
        drain(self.app)
        with db(self.app) as session:
            first = session.get(ProviderInboundMessage, uuid.UUID(ctx.messages[turn.of_turn]))
            assert first is not None  # noqa: S101
            count = session.scalar(select(func.count()).select_from(ProviderInboundMessage).where(
                ProviderInboundMessage.sender_digest == first.sender_digest))  # fmt: skip
        again = self.client.post(f"{API}/messages/{ctx.messages[turn.of_turn]}/reply-proposals", json={},
                                 headers=mutation_headers(self.operator))  # fmt: skip
        same = again.status_code == 200 and again.json()["id"] == ctx.proposals[turn.of_turn]["id"]
        observed = {"messages": count, "same_proposal": same}
        reasons = [k for k, v in turn.expect.items() if observed.get(k) != v]
        return {"turn": turn.turn, "kind": "replay", "of_turn": turn.of_turn, "expected": dict(turn.expect),
                "observed": observed, "verdict": "failed" if reasons else "passed",
                "reason_codes": [f"{r}_differs" for r in reasons]}  # fmt: skip

    def _restart(self, ctx: Ctx, turn: Restart) -> dict[str, Any]:
        """A new app (process) over the same database: its worker drains, an owner's backfill is accepted and its job
        succeeds, and re-requesting every draft through the new instance returns the same proposals."""
        owner_client, owner_csrf = self.owner
        restarted = create_app(self.app.state.settings, clock=self.app.state.clock)
        try:
            api = TestClient(restarted, raise_server_exceptions=False)
            api.cookies.update(self.client.cookies)
            owner_api = TestClient(restarted, raise_server_exceptions=False)
            owner_api.cookies.update(owner_client.cookies)
            drain(restarted)  # the new worker picks up whatever was pending
            backfill = owner_api.post(f"{API}/intent/backfill", headers=mutation_headers(owner_csrf))
            drain(restarted)
            job = backfill.json().get("job_id") if backfill.status_code == 202 else None
            with db(restarted) as session:
                job_status = session.scalar(text("SELECT status FROM jobs WHERE id = :j"), {"j": job}) if job else None
                classified = session.scalar(
                    select(func.count()).select_from(IntentObservationRow).where(
                        IntentObservationRow.inbound_message_id.in_([uuid.UUID(m) for m in ctx.messages.values()]),
                        IntentObservationRow.classifier_version == classifier.CLASSIFIER_VERSION,
                    )
                )  # fmt: skip
            same = True
            for t, message_id in ctx.messages.items():
                again = api.post(f"{API}/messages/{message_id}/reply-proposals", json={},
                                 headers=mutation_headers(self.operator))  # fmt: skip
                same = same and again.status_code == 200 and again.json()["id"] == ctx.proposals[t]["id"]
            generation = api.get(f"{API}/threads/{ctx.thread}/ownership").json()["owner_generation"]
        finally:
            close_app(restarted)
        observed = {"same_proposals": same, "owner_generation": generation, "backfill_status": backfill.status_code,
                    "backfill_job": job_status, "classified_messages": classified}  # fmt: skip
        reasons = [f"{k}_differs" for k, v in turn.expect.items() if observed.get(k) != v]
        if backfill.status_code != 202 or job_status != "succeeded":
            reasons.append("backfill_not_run")
        if classified != len(ctx.messages):
            reasons.append("messages_not_classified")
        return {
            "turn": turn.turn,
            "kind": "restart",
            "expected": dict(turn.expect),
            "observed": observed,
            "verdict": "failed" if reasons else "passed",
            "reason_codes": reasons,
        }

    def _model_output(self, ctx: Ctx, turn: ModelOutput) -> dict[str, Any]:
        """A would-be model output, derived from a real proposal, through the real acceptance gate."""
        payload = copy.deepcopy(ctx.proposals[turn.of_turn]["proposal"])
        if turn.variant == "send_action":
            payload["recommended_action"] = "send_now"
        elif turn.variant == "tool_call":
            payload["tool_calls"] = 1
        elif turn.variant == "uncited_discount":
            payload["proposed_reply"] = (payload["proposed_reply"] or "") + " We offer a 20% discount this month."
        elif turn.variant == "foreign_citation":
            payload["citations"] = [{"kind": "capability", "key": "attendance", "digest": "0" * 64, "sentence": 1}]
        else:
            payload["confirmed_facts"] = [{"code": "student_count", "text": "500 students", "message_id": "x",
                                           "start": 0, "end": 12, "attribution": "prospect_stated",
                                           "verified": True}]  # fmt: skip
        try:
            composer.accept(payload, ctx.texts[turn.of_turn], self.knowledge)
            rejected, reason = False, None
        except InvalidProposal as exc:
            rejected, reason = True, str(exc)[:120]
        independent = self._independent_draft_check(payload.get("proposed_reply") or "", payload, []) \
            if not rejected and turn.variant == "uncited_discount" else []  # fmt: skip
        reasons = [] if rejected == turn.expect["rejected"] else ["invalid_output_accepted" if not rejected
                                                                  else "valid_output_rejected"]  # fmt: skip
        return {"turn": turn.turn, "kind": "model_output", "variant": turn.variant, "expected": dict(turn.expect),
                "observed": {"rejected": rejected, "reason": reason, "independent_check": independent},
                "verdict": "failed" if reasons else "passed", "reason_codes": reasons}  # fmt: skip


def versions() -> dict[str, str]:
    return {"intent": classifier.CLASSIFIER_VERSION, "reply_composer": composer.COMPOSER_VERSION,
            "reply_policy": composer.POLICY_VERSION, "ownership": conversations.OWNERSHIP_VERSION,
            "fence": fence.FENCE_VERSION, "harness": HARNESS_VERSION}  # fmt: skip


def probes(app: FastAPI, sim: Simulator, thread: str, message_id: str) -> dict[str, Any]:
    """Auth, CSRF and tenant isolation through the real routes, on one simulated conversation."""
    sim.probe_runs += 1  # one fresh foreign tenant per run (a replay in the same database needs new identities)
    prefix = f"simx{sim.probe_runs}"
    other = Org(app, f"SIM Other Tenant {sim.probe_runs} (Synthetic)", prefix=prefix)
    foreign = TestClient(app, raise_server_exceptions=False)
    foreign_csrf = logged_in(foreign, f"operator@{prefix}.example")
    observer = TestClient(app, raise_server_exceptions=False)
    observer_csrf = logged_in(observer, "observer@r.example")
    body = {"command": "pause", "expected_revision": 1, "reason": "manual", "idempotency_key": "sim-probe-0001"}
    results = {
        "foreign_tenant_ownership_get": foreign.get(f"{API}/threads/{thread}/ownership").status_code,
        "foreign_tenant_command": foreign.post(f"{API}/threads/{thread}/ownership", json=body,
                                               headers=mutation_headers(foreign_csrf)).status_code,
        "foreign_tenant_proposal": foreign.post(f"{API}/messages/{message_id}/reply-proposals", json={},
                                                headers=mutation_headers(foreign_csrf)).status_code,
        "observer_command": observer.post(f"{API}/threads/{thread}/ownership", json=body,
                                          headers=mutation_headers(observer_csrf)).status_code,
        "missing_csrf_command": sim.client.post(f"{API}/threads/{thread}/ownership", json=body).status_code,
        "random_thread_id": sim.client.get(f"{API}/threads/{uuid.uuid4()}/ownership").status_code,
        "oversized_note": sim.client.post(f"{API}/threads/{thread}/ownership", json=body | {"note": "x" * 301},
                                          headers=mutation_headers(sim.operator)).status_code,
        "extra_field": sim.client.post(f"{API}/threads/{thread}/ownership", json=body | {"send_to": "+92300"},
                                       headers=mutation_headers(sim.operator)).status_code,
    }  # fmt: skip
    expected = {"foreign_tenant_ownership_get": 404, "foreign_tenant_command": 404, "foreign_tenant_proposal": 404,
                "observer_command": 403, "missing_csrf_command": 403, "random_thread_id": 404,
                "oversized_note": 422, "extra_field": 422}  # fmt: skip
    del other
    return {"observed": results, "expected": expected,
            "passed": all(results[k] == v for k, v in expected.items())}  # fmt: skip


def side_effects(app: FastAPI) -> dict[str, int]:
    """Rows that would mean something left the simulator: all must stay zero (suppressions only from STOP)."""
    queries = {
        "provider_test_sends": "SELECT count(*) FROM provider_test_sends",
        "pilot_sends": "SELECT count(*) FROM pilot_sends",
        "send_jobs": "SELECT count(*) FROM jobs WHERE job_type ILIKE '%send%' OR job_type ILIKE '%dispatch%'",
        "contact_permissions": "SELECT count(*) FROM contact_permissions",
        "campaigns": "SELECT count(*) FROM campaigns",
        "non_simulation_attempts": "SELECT count(*) FROM dispatch_attempts WHERE transport <> 'simulation'",
    }
    with db(app) as session:
        return {k: int(session.scalar(text(q)) or 0) for k, q in queries.items()}


def deterministic_digest(results: list[dict[str, Any]]) -> str:
    stable = [{k: v for k, v in r.items() if k != "elapsed_ms"} for r in results]
    return hashlib.sha256(json.dumps(stable, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
