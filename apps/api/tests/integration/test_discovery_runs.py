"""P2.4 acceptance RUN-01..RUN-09 (API + P1.5 worker + real Postgres; providers are offline or stubbed).

RUN-10 (browser journey) lives in apps/web/e2e/discovery.spec.ts.
"""

import random
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.accounts.models import Account, AccountAlias, AccountFact, ActionAudit, SourceRecord
from app.auth.models import Role, User
from app.auth.service import Actor
from app.core.clock import FixedClock
from app.core.errors import Conflict
from app.core.settings import Settings
from app.discovery import osm, runs
from app.discovery.models import DiscoveryCandidate, DiscoveryReviewDecision, DiscoveryRun, DiscoveryRunCandidate
from app.egress.https_client import UpstreamTransient
from app.jobs import registry as job_registry
from app.jobs import runner
from app.jobs.models import Job, OutboxEvent
from app.main import close_app, create_app
from app.resolution import service as resolution_service
from app.resolution.models import CandidateAccountLink
from tests.integration.auth_helpers import add_organization, add_user, db, logged_in, mutation_headers
from tests.integration.test_discovery_live import BBOX, GOOD, FakeHttp, element, overpass, reviewed

FIXTURE = "fixture_lahore_schools"
REASON = "Reviewed the listing and source link"


@pytest.fixture(autouse=True)
def worker_settings(monkeypatch: pytest.MonkeyPatch, app_settings: Settings) -> None:
    monkeypatch.setattr(runs, "SETTINGS", lambda: app_settings)


def worker(app: FastAPI, name: str = "worker-a") -> runner.JobRunner:
    clock: FixedClock = app.state.clock
    return runner.JobRunner(app.state.session_factory, worker_id=name, environment="test", sink=runner.NoSink(),
                            wake_client=None, heartbeat=lambda: None, now_fn=lambda _db: clock.now(),
                            rng=random.Random(7))  # fmt: skip


def org_with(app: FastAPI, name: str, roles: dict[str, Role]) -> uuid.UUID:
    org = add_organization(app, name)
    for email, role in roles.items():
        add_user(app, org, email, role=role)
    return org


def key() -> str:
    return f"run-{uuid.uuid4().hex[:16]}"


def start(client: TestClient, csrf: str, provider: str = FIXTURE, **budget: Any) -> Any:
    body = {"provider": provider, "budget": {"max_candidates": 30, **budget}, "idempotency_key": key()}
    return client.post("/api/v1/discovery/runs", json=body, headers=mutation_headers(csrf))


def count(app: FastAPI, model: type[Any], **where: Any) -> int:
    with db(app) as session:
        query = select(func.count()).select_from(model)
        for name, value in where.items():
            query = query.where(getattr(model, name) == value)
        return int(session.scalar(query) or 0)


def decide(client: TestClient, csrf: str, run_id: str, item: dict[str, Any], action: str, **extra: Any) -> Any:
    body = {"action": action, "expected_version": item["version"], "idempotency_key": key(), "reason": REASON, **extra}
    return client.post(f"/api/v1/discovery/runs/{run_id}/candidates/{item['candidate_id']}/decision", json=body,
                       headers=mutation_headers(csrf))  # fmt: skip


@pytest.fixture
def operator(app: FastAPI, client: TestClient) -> Iterator[str]:
    org_with(app, "Runs Org", {"owner@runs.example": Role.OWNER, "operator@runs.example": Role.OPERATOR,
                               "observer@runs.example": Role.OBSERVER})  # fmt: skip
    yield logged_in(client, "operator@runs.example")


def completed_fixture_run(app: FastAPI, client: TestClient, csrf: str) -> tuple[str, list[dict[str, Any]]]:
    created = start(client, csrf)
    assert created.status_code == 202, created.text
    assert [o.status for o in worker(app).run_once()] == ["succeeded"]
    run_id = created.json()["id"]
    return run_id, client.get(f"/api/v1/discovery/runs/{run_id}/candidates").json()["items"]


# --- RUN-01 -----------------------------------------------------------------------------------------------


def test_run_01_operator_start_commits_run_job_and_outbox_atomically(
    app: FastAPI, client: TestClient, operator: str
) -> None:
    sources = client.get("/api/v1/discovery/sources").json()
    offered = [s["provider"] for s in sources["sources"]]
    assert offered == [FIXTURE, "operator_seed_csv"]  # OSM is not offered while unreviewed; CSV review always is
    assert sources["budget_ceilings"] == {"max_candidates": 30, "max_search_pages": 5, "max_fetches": 20,
                                          "max_seconds": 45}  # fmt: skip
    created = start(client, operator, max_candidates=10, max_seconds=30)
    assert created.status_code == 202, created.text
    run = created.json()
    assert (run["status"], run["provider"], run["synthetic"], run["exhaustive"]) == ("pending", FIXTURE, True, False)
    assert run["budget"] == {"max_candidates": 10, "max_search_pages": 5, "max_fetches": 20, "max_seconds": 30}
    with db(app) as session:
        job = session.scalar(select(Job))
        assert job is not None and (job.job_type, job.payload_json) == ("discovery.run", {"run_id": run["id"]})
        assert str(job.id) == run["job_id"] and job.status == "pending"
        event = session.scalar(select(OutboxEvent))
        assert event is not None and event.payload_json["job_id"] == run["job_id"]
        audit = session.scalar(select(ActionAudit).where(ActionAudit.action_type == "discovery.run_requested"))
        assert audit is not None and audit.details_json["budget"]["max_candidates"] == 10


# --- RUN-02 -----------------------------------------------------------------------------------------------


def test_run_02_denials_happen_before_any_write(app: FastAPI, client: TestClient, operator: str) -> None:
    base = {"provider": FIXTURE, "budget": {"max_candidates": 5}, "idempotency_key": key()}
    assert client.post("/api/v1/discovery/runs", json=base).status_code == 403  # missing CSRF token
    for body, status in [
        ({**base, "provider": "osm_overpass_schools"}, 400),  # not reviewed: refused before enqueue
        ({**base, "provider": "google_places"}, 400),
        ({**base, "budget": {"max_candidates": 31}}, 422),
        ({**base, "budget": {"max_seconds": 600}}, 422),
        ({**base, "bbox": "30,73,32,75"}, 422),
        ({**base, "endpoint": "http://169.254.169.254/"}, 422),
        ({**base, "organization_id": str(uuid.uuid4())}, 422),
    ]:
        assert (
            client.post("/api/v1/discovery/runs", json=body, headers=mutation_headers(operator)).status_code == status
        )
    client.cookies.clear()
    csrf = logged_in(client, "observer@runs.example")
    assert client.get("/api/v1/discovery/runs").status_code == 200
    assert client.post("/api/v1/discovery/runs", json=base, headers=mutation_headers(csrf)).status_code == 403
    client.cookies.clear()
    assert client.post("/api/v1/discovery/runs", json=base).status_code == 401
    assert count(app, DiscoveryRun) == count(app, Job) == count(app, OutboxEvent) == 0

    csrf = logged_in(client, "operator@runs.example")
    run_id = start(client, csrf).json()["id"]
    org_with(app, "Other Org", {"owner@other.example": Role.OWNER})
    client.cookies.clear()
    other = logged_in(client, "owner@other.example")
    assert client.get(f"/api/v1/discovery/runs/{run_id}").status_code == 404
    assert client.get(f"/api/v1/discovery/runs/{run_id}/candidates").status_code == 404
    assert client.post(f"/api/v1/discovery/runs/{run_id}/cancel", headers=mutation_headers(other)).status_code == 404
    assert client.get("/api/v1/discovery/runs").json()["items"] == []


# --- RUN-03 -----------------------------------------------------------------------------------------------


def test_run_03_worker_progress_counts_and_evidence_survive_reload(
    app: FastAPI, client: TestClient, operator: str
) -> None:
    created = start(client, operator)
    run_id = created.json()["id"]
    assert client.get(f"/api/v1/discovery/runs/{run_id}").json()["status"] == "pending"
    assert [o.status for o in worker(app).run_once()] == ["succeeded"]
    assert worker(app).run_once() == []
    run = client.get(f"/api/v1/discovery/runs/{run_id}").json()
    assert (run["status"], run["examined_count"], run["staged_count"], run["displayed_count"]) == ("completed", 9, 4, 4)
    assert run["rejected_count"] == 5 and run["truncated"] is False and run["job_status"] == "succeeded"
    assert run["usage"]["search_pages"] == 3 and run["review_counts"]["pending"] == 4 and run["exhaustive"] is False
    first = client.get(f"/api/v1/discovery/runs/{run_id}/candidates").json()
    again = client.get(f"/api/v1/discovery/runs/{run_id}/candidates").json()
    assert first == again and first["synthetic"] is True and len(first["items"]) == 4
    item = first["items"][0]
    assert item["verification"] == "unverified" and item["review_status"] == "pending"
    assert item["source_url"].startswith("https://school.fixture.example/")
    assert set(item["unknowns"]) >= {"ownership", "decision_authority", "software", "contactability", "need"}
    assert count(app, Account) == 0


# --- RUN-04 -----------------------------------------------------------------------------------------------


@pytest.fixture
def osm_app(
    app_settings: Settings, clock: FixedClock, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., FastAPI]]:
    """An app whose settings carry a complete owner review, with the Overpass transport stubbed."""
    live = reviewed(app_settings)
    monkeypatch.setattr(runs, "SETTINGS", lambda: live)
    made: list[FastAPI] = []

    def make(*responses: bytes | Exception) -> FastAPI:
        http = FakeHttp(*responses)
        monkeypatch.setattr(runs, "build_adapter", lambda provider, settings, now: osm.OsmOverpassAdapter(
            osm.descriptor_from_settings(settings), endpoint=settings.osm_endpoint, bbox=BBOX, http=http,
            now=clock.now))  # fmt: skip
        if not made:
            made.append(create_app(live, clock=clock))
        made[0].state.http = http
        return made[0]

    yield make
    for instance in made:
        close_app(instance)


def osm_run(osm_app: Callable[..., FastAPI], *responses: bytes | Exception) -> tuple[FastAPI, dict[str, Any]]:
    live = osm_app(*responses)
    client = TestClient(live, raise_server_exceptions=False)
    csrf = logged_in(client, "operator@runs.example")
    created = start(client, csrf, provider="osm_overpass_schools")
    assert created.status_code == 202, created.text
    worker(live).run_once()
    return live, client.get(f"/api/v1/discovery/runs/{created.json()['id']}").json()


def test_run_04_truncation_rate_limit_empty_and_stale_policy_are_truthful(
    app: FastAPI, operator: str, osm_app: Callable[..., FastAPI], monkeypatch: pytest.MonkeyPatch,
    app_settings: Settings,
) -> None:  # fmt: skip
    many = [element("node", 7000 + i, f"Synthetic Bulk School {i:02d} (test)") for i in range(45)]
    live, run = osm_run(osm_app, overpass(many))
    assert (run["status"], run["truncated"], run["displayed_count"], run["stop_reason"]) == (
        "completed",
        True,
        30,
        "candidate_cap",
    )
    assert "OpenStreetMap contributors" in run["attribution"] and live.state.http.requests == 1

    _, limited = osm_run(osm_app, UpstreamTransient("rate_limited", 300.0))
    assert (limited["status"], limited["partial_reason"], limited["displayed_count"]) == ("partial", "rate_limited", 0)

    _, empty = osm_run(osm_app, overpass([]))
    assert (empty["status"], empty["displayed_count"], empty["truncated"]) == ("completed", 0, False)

    live = osm_app(overpass(GOOD))
    client = TestClient(live, raise_server_exceptions=False)
    csrf = logged_in(client, "operator@runs.example")
    run_id = start(client, csrf, provider="osm_overpass_schools").json()["id"]
    monkeypatch.setattr(runs, "SETTINGS", lambda: app_settings)  # owner withdrew the review before execution
    worker(live).run_once()  # the fake transport stays wired, so any request would be counted below
    stale = client.get(f"/api/v1/discovery/runs/{run_id}").json()
    assert (stale["status"], stale["error_code"], stale["displayed_count"]) == ("failed", "provider_disabled", 0)
    assert live.state.http.requests == 0
    with db(app) as session:
        assert session.scalar(select(func.count()).select_from(DiscoveryCandidate)) == 30  # only the first run's


# --- RUN-05 -----------------------------------------------------------------------------------------------


def test_run_05_create_replay_conflict_and_duplicate_workers(app: FastAPI, client: TestClient, operator: str) -> None:
    body = {"provider": FIXTURE, "budget": {"max_candidates": 10}, "idempotency_key": "same-key-0001"}
    first = client.post("/api/v1/discovery/runs", json=body, headers=mutation_headers(operator))
    again = client.post("/api/v1/discovery/runs", json=body, headers=mutation_headers(operator))
    assert (first.status_code, again.status_code, again.json()["replayed"]) == (202, 202, True)
    assert first.json()["id"] == again.json()["id"]
    changed = {**body, "budget": {"max_candidates": 11}}
    assert client.post("/api/v1/discovery/runs", json=changed, headers=mutation_headers(operator)).status_code == 409
    assert count(app, DiscoveryRun) == count(app, Job) == 1

    clock: FixedClock = app.state.clock
    with db(app) as session:  # worker A claims, then stalls past its lease
        [stale] = runner.claim_due_jobs(session, worker_id="stalled", max_items=1, now=clock.now())
    clock.advance(timedelta(seconds=61))
    assert [o.status for o in worker(app, "rescuer").run_once()] == ["succeeded"]
    late = runner.execute(app.state.session_factory, stale, environment="test", now_fn=lambda _db: clock.now(),
                          rng=random.Random(1))  # fmt: skip
    assert late.status == "lease_lost"
    run = client.get(f"/api/v1/discovery/runs/{first.json()['id']}").json()
    assert (run["status"], run["displayed_count"]) == ("completed", 4)
    assert count(app, DiscoveryRunCandidate) == 4 and count(app, DiscoveryCandidate) == 4


def test_run_05_concurrent_identical_creates_make_one_run(app: FastAPI, operator: str) -> None:
    with db(app) as session:
        op = session.scalar(select(User).where(User.role == Role.OPERATOR))
        assert op is not None
        actor = Actor(user_id=op.id, organization_id=op.organization_id, role=Role.OPERATOR,
                      session_id=uuid.uuid4(), verifier="")  # fmt: skip
    results: list[Any] = []
    barrier = threading.Barrier(3)

    def create() -> None:
        barrier.wait(timeout=10)
        with db(app) as session:
            results.append(runs.create_run(session, actor=actor, clock=app.state.clock, settings=app.state.settings,
                                           provider=FIXTURE, budget=runs.RunBudget(max_candidates=5),
                                           idempotency_key="race-key-0001"))  # fmt: skip

    threads = [threading.Thread(target=create) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(created for _, created in results) == [False, False, True]
    assert len({run.id for run, _ in results}) == 1 and count(app, Job) == 1


# --- RUN-06 -----------------------------------------------------------------------------------------------


def test_run_06_accept_new_is_one_audited_account_with_source_proof(
    app: FastAPI, client: TestClient, operator: str
) -> None:
    run_id, items = completed_fixture_run(app, client, operator)
    item = next(i for i in items if i["external_key"] == "gulberg-science")
    body = {"action": "accept_new", "expected_version": 1, "idempotency_key": "accept-key-001", "reason": REASON}
    url = f"/api/v1/discovery/runs/{run_id}/candidates/{item['candidate_id']}/decision"
    accepted = client.post(url, json=body, headers=mutation_headers(operator))
    assert accepted.status_code == 200, accepted.text
    account_id = accepted.json()["account_id"]
    replay = client.post(url, json=body, headers=mutation_headers(operator))
    assert replay.json() | {"replayed": False} == accepted.json() and replay.json()["replayed"] is True
    assert (
        client.post(url, json={**body, "reason": "Different reason"}, headers=mutation_headers(operator)).status_code
        == 409
    )
    assert count(app, Account) == 1 and count(app, DiscoveryReviewDecision) == 1
    detail = client.get(f"/api/v1/accounts/{account_id}").json()
    assert (detail["status"], detail["city"], detail["facts"]) == ("discovered", "Lahore", [])
    with db(app) as session:
        link = session.scalar(select(CandidateAccountLink))
        candidate = session.get(DiscoveryCandidate, uuid.UUID(item["candidate_id"]))
        audit = session.scalar(select(ActionAudit).where(ActionAudit.action_type == "account.created"))
        assert link is not None and str(link.account_id) == account_id and candidate is not None
        assert candidate.status == "admitted" and audit is not None
        assert audit.details_json["origin"] == "discovery_review" and audit.details_json["source_record_id"]
    assert count(app, AccountFact) == 0  # nothing about needs, contacts or campuses is inferred


def test_run_06_concurrent_accepts_converge_on_one_account(app: FastAPI, client: TestClient, operator: str) -> None:
    run_id, items = completed_fixture_run(app, client, operator)
    item = items[0]
    add_user(app, _org(app), "operator2@runs.example", role=Role.OPERATOR)
    with db(app) as session:
        operators = list(session.scalars(select(User).where(User.role == Role.OPERATOR)))
    actors = [
        Actor(user_id=u.id, organization_id=u.organization_id, role=Role.OPERATOR, session_id=uuid.uuid4(), verifier="")
        for u in operators
    ]
    results: list[Any] = []
    barrier = threading.Barrier(2)

    def accept(actor: Any) -> None:
        barrier.wait(timeout=10)
        with db(app) as session:
            try:
                result = runs.review_candidate(
                    session, actor=actor, clock=app.state.clock, environment="test", run_id=uuid.UUID(run_id),
                    candidate_id=uuid.UUID(item["candidate_id"]), action="accept_new", expected_version=1,
                    idempotency_key=key(), reason=REASON,
                )  # fmt: skip
                results.append(result)
            except Exception as exc:  # noqa: BLE001  # asserted below
                results.append(exc)

    threads = [threading.Thread(target=accept, args=(a,)) for a in actors]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(isinstance(r, runs.ReviewResult) for r in results), results
    assert len({r.account_id for r in results}) == 1 and sorted(r.converged for r in results) == [False, True]
    assert count(app, Account) == 1 and count(app, CandidateAccountLink) == 1


def _org(app: FastAPI) -> uuid.UUID:
    with db(app) as session:
        run = session.scalar(select(DiscoveryRun))
        assert run is not None
        org: uuid.UUID = run.organization_id
        return org


# --- RUN-07 -----------------------------------------------------------------------------------------------


def test_run_07_attach_requires_reviewed_identity_and_reject_never_merges(
    app: FastAPI, client: TestClient, operator: str
) -> None:
    run_id, items = completed_fixture_run(app, client, operator)
    target, other = items[0], items[1]
    body = {"canonical_name": "Unrelated Fixture Campus", "locality": "Gulberg"}
    existing = client.post("/api/v1/accounts", json=body, headers=mutation_headers(operator)).json()["id"]
    refused = decide(client, operator, run_id, target, "attach_existing", existing_account_id=existing)
    assert refused.status_code == 409 and "same campus" in refused.json()["error"]["message"]
    rejected = decide(client, operator, run_id, other, "reject")
    assert rejected.status_code == 200 and rejected.json()["review_status"] == "rejected"
    deferred = decide(client, operator, run_id, target, "defer")
    assert deferred.json()["review_status"] == "deferred"
    assert count(app, Account) == 1 and count(app, CandidateAccountLink) == 0  # only the manual account


def test_run_07_cancel_pending_and_running_never_resurrects_and_keeps_admissions(
    app: FastAPI, client: TestClient, operator: str, osm_app: Callable[..., FastAPI]
) -> None:
    run_id, items = completed_fixture_run(app, client, operator)
    admitted = decide(client, operator, run_id, items[0], "accept_new").json()["account_id"]

    pending = start(client, operator).json()["id"]
    cancelled = client.post(f"/api/v1/discovery/runs/{pending}/cancel", headers=mutation_headers(operator)).json()
    assert (cancelled["status"], cancelled["job_status"]) == ("cancelled", "cancelled")
    again = client.post(f"/api/v1/discovery/runs/{pending}/cancel", headers=mutation_headers(operator)).json()
    assert again["status"] == "cancelled" and again["version"] == cancelled["version"]
    assert worker(app).run_once() == []  # a cancelled job is never claimed

    live = osm_app(overpass(GOOD))
    live_client = TestClient(live, raise_server_exceptions=False)
    csrf = logged_in(live_client, "operator@runs.example")
    running = start(live_client, csrf, provider="osm_overpass_schools").json()["id"]
    live.state.http.on_call = lambda: live_client.post(f"/api/v1/discovery/runs/{running}/cancel",
                                                       headers=mutation_headers(csrf))  # fmt: skip
    worker(live).run_once()
    final = live_client.get(f"/api/v1/discovery/runs/{running}").json()
    assert (final["status"], final["stop_reason"], final["displayed_count"]) == ("cancelled", "cancelled", 0)
    with db(app) as session:  # a late duplicate delivery cannot resurrect it
        job = session.scalar(select(Job).where(Job.id == uuid.UUID(final["job_id"])))
        assert job is not None
        result = runs.handle_run_job(session, _ctx(job, app), job_registry.DiscoveryRunPayload(run_id=running))
        assert result["skipped"] is True
    assert live_client.get(f"/api/v1/discovery/runs/{running}").json()["status"] == "cancelled"
    assert client.get(f"/api/v1/accounts/{admitted}").status_code == 200  # admissions survive cancellations


def _ctx(job: Job, app: FastAPI) -> Any:
    return job_registry.JobContext(job.id, job.organization_id, 2, app.state.clock.now(), "test", 3)


# --- RUN-08 -----------------------------------------------------------------------------------------------


def test_run_08_expired_rights_stale_version_and_foreign_ids_are_refused(
    app: FastAPI, client: TestClient, operator: str, clock: FixedClock
) -> None:
    run_id, items = completed_fixture_run(app, client, operator)
    first, second = items[0], items[1]
    stale = {**second, "version": 7}
    assert decide(client, operator, run_id, stale, "defer").status_code == 409

    org_with(app, "Foreign Org", {"owner@foreign.example": Role.OWNER})
    foreign_client = TestClient(app, raise_server_exceptions=False)
    foreign = logged_in(foreign_client, "owner@foreign.example")
    foreign_account = foreign_client.post("/api/v1/accounts", json={"canonical_name": "Foreign Fixture School"},
                                          headers=mutation_headers(foreign)).json()["id"]  # fmt: skip
    assert (
        decide(client, operator, run_id, second, "attach_existing", existing_account_id=foreign_account).status_code
        == 404
    )
    assert decide(foreign_client, foreign, run_id, first, "accept_new").status_code == 404

    client.cookies.clear()
    observer = logged_in(client, "observer@runs.example")
    assert decide(client, observer, run_id, first, "accept_new").status_code == 403
    clock.advance(timedelta(days=400))  # past the 30-day provenance retention (sessions expire too)
    client.cookies.clear()
    csrf = logged_in(client, "operator@runs.example")
    expired = decide(client, csrf, run_id, first, "accept_new")
    assert expired.status_code == 409 and "rights_expired" in expired.json()["error"]["message"]
    assert count(app, Account, organization_id=_org(app)) == 0 and count(app, CandidateAccountLink) == 0


# --- RUN-09 -----------------------------------------------------------------------------------------------


def test_run_09_unicode_and_long_names_round_trip_and_survive_restart(
    app: FastAPI, operator: str, osm_app: Callable[..., FastAPI], app_settings: Settings, clock: FixedClock
) -> None:
    long_name = "Synthetic " + "Long Name School " * 14
    urdu = {"name:ur": "مصنوعی لاہور اسکول <b>ٹیسٹ</b>"}
    elements = [
        element("node", 9001, long_name.strip()[:250]),
        element("node", 9002, "Synthetic Urdu School", lat=31.45, lon=74.25, tags=urdu),
    ]
    live, run = osm_run(osm_app, overpass(elements))
    client = TestClient(live, raise_server_exceptions=False)
    csrf = logged_in(client, "operator@runs.example")
    items = client.get(f"/api/v1/discovery/runs/{run['id']}/candidates").json()["items"]
    by_key = {i["external_key"]: i for i in items}
    assert by_key["node/9002"]["name_local"] == "مصنوعی لاہور اسکول <b>ٹیسٹ</b>"  # raw text; the UI escapes it
    assert len(by_key["node/9001"]["display_name"]) == len(long_name.strip()[:250])
    accepted = decide(client, csrf, run["id"], by_key["node/9002"], "accept_new")
    assert accepted.status_code == 200, accepted.text
    account = accepted.json()["account_id"]
    with db(live) as session:
        aliases = list(session.scalars(select(AccountAlias.normalized_name)))
    assert any("مصنوعی" in a for a in aliases)  # the Urdu spelling is kept as an alias

    close_app(live)
    restarted = create_app(reviewed(app_settings), clock=clock)
    try:
        again = TestClient(restarted, raise_server_exceptions=False)
        logged_in(again, "operator@runs.example")
        reloaded = again.get(f"/api/v1/discovery/runs/{run['id']}").json()
        assert (reloaded["status"], reloaded["review_counts"]["accepted"]) == ("completed", 1)
        assert again.get(f"/api/v1/accounts/{account}").json()["canonical_name"] == "Synthetic Urdu School"
    finally:
        close_app(restarted)


def test_run_07_open_same_campus_match_blocks_new_account_until_decided(
    app: FastAPI, operator: str, osm_app: Callable[..., FastAPI]
) -> None:
    co_located = [element("node", 9101, "Synthetic Roots School"), element("node", 9102, "Synthetic Maarif School")]
    live, run = osm_run(osm_app, overpass(co_located))
    client = TestClient(live, raise_server_exceptions=False)
    csrf = logged_in(client, "operator@runs.example")
    items = client.get(f"/api/v1/discovery/runs/{run['id']}/candidates").json()["items"]
    (match,) = items[0]["matches"]
    assert (match["resolution"], match["reason_codes"]) == ("suggest_review", ["co_located_different_names"])
    blocked = decide(client, csrf, run["id"], items[0], "accept_new")
    assert blocked.status_code == 409 and "same-campus" in blocked.json()["error"]["message"]
    assert count(app, Account) == 0
    distinct = client.post(
        f"/api/v1/identity/suggestions/{match['suggestion_id']}/decisions",
        json={"command_id": str(uuid.uuid4()), "action": "mark_distinct", "expected_version": match["version"],
              "reason": "Two schools share one compound"},
        headers=mutation_headers(csrf),
    )  # fmt: skip
    assert distinct.status_code == 200
    accepted = decide(client, csrf, run["id"], items[0], "accept_new")
    assert accepted.status_code == 200 and count(app, Account) == 1


def test_run_04_worker_enforces_the_snapshotted_operator_budget(
    app: FastAPI, client: TestClient, operator: str
) -> None:
    created = start(client, operator, max_candidates=2, max_search_pages=1)
    assert created.status_code == 202
    worker(app).run_once()
    run = client.get(f"/api/v1/discovery/runs/{created.json()['id']}").json()
    assert (run["displayed_count"], run["usage"]["search_pages"]) == (2, 1)
    assert run["truncated"] is True and run["status"] == "completed" and run["stop_reason"] == "candidate_cap"
    assert count(app, DiscoveryRunCandidate) == 2


def test_audit_confirmed_same_campus_pair_is_admitted_once_and_osm_rights_are_rechecked(
    app: FastAPI, operator: str, osm_app: Callable[..., FastAPI], monkeypatch: pytest.MonkeyPatch,
    app_settings: Settings,
) -> None:  # fmt: skip
    co_located = [element("node", 9201, "Synthetic Cedar School"), element("node", 9202, "Synthetic Cedar Campus")]
    live, run = osm_run(osm_app, overpass(co_located))
    client = TestClient(live, raise_server_exceptions=False)
    csrf = logged_in(client, "operator@runs.example")
    items = client.get(f"/api/v1/discovery/runs/{run['id']}/candidates").json()["items"]
    (match,) = items[0]["matches"]
    confirmed = client.post(
        f"/api/v1/identity/suggestions/{match['suggestion_id']}/decisions",
        json={"command_id": str(uuid.uuid4()), "action": "confirm_same_campus", "expected_version": match["version"],
              "reason": "One campus, two listings"},
        headers=mutation_headers(csrf),
    )  # fmt: skip
    assert confirmed.status_code == 200
    first = decide(client, csrf, run["id"], items[0], "accept_new")
    assert first.status_code == 200 and count(app, Account) == 1
    # The owner withdraws OSM before the twin is reviewed: admission re-checks the live provider policy.
    monkeypatch.setattr(runs, "SETTINGS", lambda: app_settings)
    withdrawn = decide(client, csrf, run["id"], items[1], "accept_new")
    assert withdrawn.status_code == 409 and "cannot admit" in withdrawn.json()["error"]["message"]
    monkeypatch.setattr(runs, "SETTINGS", lambda: reviewed(app_settings))
    twin = decide(client, csrf, run["id"], items[1], "accept_new")
    assert twin.status_code == 200 and count(app, Account) == 1  # joined, never duplicated
    assert twin.json()["account_id"] == first.json()["account_id"]


SEED_CSV = (
    "school_name,city,locality,source_reference\n"
    "Synthetic Seed Grammar (test),Lahore,Johar Town,Owner directory p.20\n"
    "Synthetic Seed Model (test),Lahore,Gulberg,Owner directory p.21\n"
)


def test_seed_review_run_makes_operator_csv_rows_reviewable_and_admittable(
    app: FastAPI, client: TestClient, operator: str
) -> None:
    """P2.2's CSV fallback reaches P2.4 admission: a review run over one import's staged rows, nothing fetched."""
    owner = TestClient(app, raise_server_exceptions=False)
    csrf = logged_in(owner, "owner@runs.example")
    imported = owner.post(
        "/api/v1/discovery/seed-imports",
        json={"source_label": "Owner directory", "csv_text": SEED_CSV,
              "permission_declaration": "Typed by our own staff from a printed directory we own; internal use."},
        headers=mutation_headers(csrf),
    )  # fmt: skip
    assert imported.status_code == 201, imported.text
    import_id = imported.json()["import_id"]
    listed = client.get("/api/v1/discovery/seed-imports").json()["items"]
    assert [i["id"] for i in listed] == [import_id]
    seed = "operator_seed_csv"
    assert start(client, operator, provider=seed).status_code == 400  # which import?
    assert start(client, operator, seed_import_id=import_id).status_code == 400  # not for other sources
    assert start(client, operator, provider=seed, seed_import_id=str(uuid.uuid4())).status_code == 404
    created = start(client, operator, provider=seed, seed_import_id=import_id)
    assert created.status_code == 202, created.text
    assert [o.status for o in worker(app).run_once()] == ["succeeded"]
    run_id = created.json()["id"]
    run = client.get(f"/api/v1/discovery/runs/{run_id}").json()
    assert (run["status"], run["displayed_count"]) == ("completed", 2)
    items = client.get(f"/api/v1/discovery/runs/{run_id}/candidates").json()["items"]
    assert {i["display_name"] for i in items} == {"Synthetic Seed Grammar (test)", "Synthetic Seed Model (test)"}
    admitted = decide(client, operator, run_id, items[0], "accept_new")
    assert admitted.status_code == 200, admitted.text
    assert count(app, Account) == 1


# --- Audit follow-ups (G08: F067-F071, F076) ------------------------------------------------------------------


def _review(app: FastAPI, run_id: str, item: dict[str, Any], action: Any, **extra: Any) -> runs.ReviewResult:
    with db(app) as session:
        op = session.scalar(select(User).where(User.role == Role.OPERATOR))
        assert op is not None
        actor = Actor(user_id=op.id, organization_id=op.organization_id, role=Role.OPERATOR,
                      session_id=uuid.uuid4(), verifier="")  # fmt: skip
        return runs.review_candidate(
            session, actor=actor, clock=app.state.clock, environment="test", run_id=uuid.UUID(run_id),
            candidate_id=uuid.UUID(item["candidate_id"]), action=action, expected_version=item["version"],
            idempotency_key=key(), reason=REASON, **extra,
        )  # fmt: skip


def test_audit_rejected_listing_is_not_reopened_by_a_later_run(app: FastAPI, client: TestClient, operator: str) -> None:
    first_run, first = completed_fixture_run(app, client, operator)
    second_run, second = completed_fixture_run(app, client, operator)  # same listings, pending in both runs
    target = first[0]
    assert decide(client, operator, first_run, target, "reject").status_code == 200
    twin = next(i for i in second if i["candidate_id"] == target["candidate_id"])
    assert twin["review_status"] == "pending"
    refused = decide(client, operator, second_run, twin, "accept_new")
    assert refused.status_code == 409 and "rejected in an earlier review" in refused.json()["error"]["message"]
    with pytest.raises(Conflict, match="rejected in an earlier review"):  # the identity-linked path is refused too
        _review(app, second_run, twin, "attach_existing", existing_account_id=uuid.uuid4())
    assert count(app, Account) == 0 and count(app, CandidateAccountLink) == 0

    third_run, third = completed_fixture_run(app, client, operator)
    assert target["candidate_id"] not in {i["candidate_id"] for i in third}  # unchanged content stays rejected
    assert len(third) == len(first) - 1
    assert client.get(f"/api/v1/discovery/runs/{third_run}").json()["displayed_count"] == len(third)


def test_audit_listings_become_reviewable_only_with_their_identity_suggestions(
    app: FastAPI, client: TestClient, operator: str, monkeypatch: pytest.MonkeyPatch, clock: FixedClock,
    app_settings: Settings,
) -> None:  # fmt: skip
    def crash(*_: Any, **__: Any) -> Any:
        raise RuntimeError("worker died between linking and identity resolution")

    monkeypatch.setattr(resolution_service, "run_resolution", crash)
    created = start(client, operator)
    run_id = created.json()["id"]
    assert [o.status for o in worker(app).run_once()] == ["retry_wait"]
    assert client.get(f"/api/v1/discovery/runs/{run_id}/candidates").json()["items"] == []
    assert count(app, DiscoveryRunCandidate) == 0  # nothing admissible without a same-campus check
    with db(app) as session:
        candidate = session.scalar(select(DiscoveryCandidate))
        assert candidate is not None  # staged by the runner, but not linked to the run
    refused = decide(client, operator, run_id, {"candidate_id": str(candidate.id), "version": 1}, "accept_new")
    assert refused.status_code == 404 and count(app, Account) == 0

    monkeypatch.undo()
    monkeypatch.setattr(runs, "SETTINGS", lambda: app_settings)
    clock.advance(timedelta(minutes=10))
    assert [o.status for o in worker(app).run_once()] == ["succeeded"]
    run = client.get(f"/api/v1/discovery/runs/{run_id}").json()
    assert (run["status"], run["displayed_count"]) == ("completed", 4)


def test_audit_worker_lost_last_attempt_error_and_inactive_requester_finish_the_run(
    app: FastAPI, client: TestClient, operator: str, monkeypatch: pytest.MonkeyPatch, app_settings: Settings
) -> None:
    stuck = start(client, operator).json()["id"]
    with db(app) as session:  # its worker died on the last attempt: the runner dead-lettered the job
        session.execute(text("UPDATE discovery_runs SET status = 'running', started_at = now() WHERE id = :r"),
                        {"r": stuck})  # fmt: skip
        session.execute(text("UPDATE jobs SET status = 'dead', finished_at = now(), last_error_class = 'lease_expired'"
                             " WHERE id = (SELECT job_id FROM discovery_runs WHERE id = :r)"),
                        {"r": stuck})  # fmt: skip
        session.commit()
    seen = client.get(f"/api/v1/discovery/runs/{stuck}").json()
    assert (seen["status"], seen["job_status"]) == ("running", "dead")
    fresh = start(client, operator)
    assert fresh.status_code == 202, fresh.text
    orphan = client.get(f"/api/v1/discovery/runs/{stuck}").json()
    assert (orphan["status"], orphan["error_code"]) == ("failed", "worker_lost") and orphan["finished_at"]

    def broken(*_: Any) -> Any:
        raise RuntimeError("adapter crashed")

    monkeypatch.setattr(runs, "build_adapter", broken)
    with db(app) as session:  # the next claim is the job's last attempt
        session.execute(text("UPDATE jobs SET attempts = max_attempts - 1 WHERE id = :j"),
                        {"j": fresh.json()["job_id"]})  # fmt: skip
        session.commit()
    assert [o.status for o in worker(app).run_once()] == ["succeeded"]
    failed = client.get(f"/api/v1/discovery/runs/{fresh.json()['id']}").json()
    assert (failed["status"], failed["error_code"]) == ("failed", "worker_error")

    monkeypatch.undo()
    monkeypatch.setattr(runs, "SETTINGS", lambda: app_settings)
    queued = start(client, operator).json()["id"]
    with db(app) as session:
        session.execute(text("UPDATE users SET active = false WHERE email_canonical = 'operator@runs.example'"))
        session.commit()
    assert [o.status for o in worker(app).run_once()] == ["succeeded"]
    with db(app) as session:
        run = session.get(DiscoveryRun, uuid.UUID(queued))
        assert run is not None and (run.status, run.error_code) == ("failed", "requester_not_permitted")
    assert count(app, DiscoveryRunCandidate) == 0 and count(app, Account) == 0


def test_audit_reviewed_attach_admits_the_listing_to_the_confirmed_account(
    app: FastAPI, client: TestClient, operator: str
) -> None:
    run_id, items = completed_fixture_run(app, client, operator)
    target = items[0]
    body = {"canonical_name": target["display_name"], "locality": target["locality"]}
    existing = client.post("/api/v1/accounts", json=body, headers=mutation_headers(operator)).json()["id"]
    assert client.post("/api/v1/identity/resolve", headers=mutation_headers(operator)).status_code == 200
    listed = client.get("/api/v1/identity/suggestions").json()["items"]
    (match,) = [s for s in listed if s["right_kind"] == "account" and s["left"]["id"] == target["candidate_id"]]
    assert match["right"]["id"] == existing
    blocked = decide(client, operator, run_id, target, "accept_new")  # the open match must be decided first
    assert blocked.status_code == 409
    confirmed = client.post(
        f"/api/v1/identity/suggestions/{match['id']}/decisions",
        json={"command_id": str(uuid.uuid4()), "action": "confirm_same_campus", "expected_version": match["version"],
              "reason": "Same campus: the account was typed from this listing"},
        headers=mutation_headers(operator),
    )  # fmt: skip
    assert confirmed.status_code == 200, confirmed.text
    sources_before = count(app, SourceRecord)

    attached = decide(client, operator, run_id, target, "attach_existing", existing_account_id=existing)
    assert attached.status_code == 200, attached.text
    assert (attached.json()["review_status"], attached.json()["account_id"]) == ("accepted", existing)
    assert count(app, Account) == 1 and count(app, SourceRecord) == sources_before
    with db(app) as session:
        candidate = session.get(DiscoveryCandidate, uuid.UUID(target["candidate_id"]))
        link = session.scalar(select(CandidateAccountLink))
        decision = session.scalar(select(DiscoveryReviewDecision))
        row = session.scalar(select(DiscoveryRunCandidate).where(
            DiscoveryRunCandidate.candidate_id == uuid.UUID(target["candidate_id"])))  # fmt: skip
    assert candidate is not None and candidate.status == "admitted" and candidate.source_record_id is not None
    assert link is not None and str(link.account_id) == existing and link.unlinked_at is None
    assert str(link.suggestion_id) == match["id"]  # the reviewed P2.3 link is kept, not replaced
    assert decision is not None and (decision.action, str(decision.account_id)) == ("attach_existing", existing)
    assert row is not None and str(row.account_id) == existing


def test_audit_seed_review_run_honours_a_cancellation_committed_during_resolution(
    app: FastAPI, client: TestClient, operator: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = TestClient(app, raise_server_exceptions=False)
    csrf = logged_in(owner, "owner@runs.example")
    imported = owner.post(
        "/api/v1/discovery/seed-imports",
        json={"source_label": "Owner directory", "csv_text": SEED_CSV,
              "permission_declaration": "Typed by our own staff from a printed directory we own; internal use."},
        headers=mutation_headers(csrf),
    )  # fmt: skip
    created = start(client, operator, provider="operator_seed_csv", seed_import_id=imported.json()["import_id"])
    run_id = created.json()["id"]
    real = resolution_service.run_resolution

    def cancelled_meanwhile(db_session: Any, **kwargs: Any) -> Any:
        cancel = client.post(f"/api/v1/discovery/runs/{run_id}/cancel", headers=mutation_headers(operator))
        assert cancel.status_code == 200 and cancel.json()["cancel_requested"] is True
        return real(db_session, **kwargs)

    monkeypatch.setattr(resolution_service, "run_resolution", cancelled_meanwhile)
    assert [o.status for o in worker(app).run_once()] == ["succeeded"]
    run = client.get(f"/api/v1/discovery/runs/{run_id}").json()
    assert (run["status"], run["stop_reason"], run["cancel_requested"]) == ("cancelled", "cancelled", True)


def test_audit_runs_list_shows_the_requester_and_filters_by_status_and_source(
    app: FastAPI, client: TestClient, operator: str
) -> None:
    done, _ = completed_fixture_run(app, client, operator)
    pending = start(client, operator).json()["id"]
    client.post(f"/api/v1/discovery/runs/{pending}/cancel", headers=mutation_headers(operator))
    everything = client.get("/api/v1/discovery/runs").json()["items"]
    assert {r["id"] for r in everything} == {done, pending}
    assert {r["created_by_name"] for r in everything} == {"operator user"}  # the requester's display name
    assert [r["id"] for r in client.get("/api/v1/discovery/runs?status=cancelled").json()["items"]] == [pending]
    assert [r["id"] for r in client.get("/api/v1/discovery/runs?status=completed").json()["items"]] == [done]
    assert client.get("/api/v1/discovery/runs?provider=operator_seed_csv").json()["items"] == []
    assert len(client.get(f"/api/v1/discovery/runs?provider={FIXTURE}").json()["items"]) == 2
    assert client.get("/api/v1/discovery/runs?status=exhaustive").status_code == 422
    assert client.get("/api/v1/discovery/runs?provider=https://x.example/").status_code == 422
