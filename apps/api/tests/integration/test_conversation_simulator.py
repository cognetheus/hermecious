# ruff: noqa: F401, F811  # the P5.4 inbox fixtures are imported and requested by name
"""P6.4 SIM-02..10: the conversation simulator against the REAL P5.2→P6.3 code (real Postgres, fake transport).

`bash scripts/simulate.sh [scenario_id|cluster ...]` runs `test_sim_run` with a selection and writes
`report.json` and `report.md` to `apps/api/sim-reports/`. Without a selection, every scenario runs.
"""

import dataclasses
import json
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.conversations import fence
from app.intent import classifier
from app.replies import composer
from app.replies.schema import ReplyProposal
from tests.conversation_sim import harness, report
from tests.conversation_sim.schema import FIXTURES, Scenario, load
from tests.integration.test_inbox import CONTENT_KEY, operator, org, owner
from tests.integration.test_research import Org
from tests.integration.test_whatsapp_test_sends import configure

pytestmark = pytest.mark.usefixtures("app")
SEED = 6400  # nothing is random; recorded so a run can be replayed exactly
NAMESPACE = uuid.UUID("6f1c2d34-0000-4000-8000-000000006400")


@pytest.fixture(autouse=True)
def worker_content_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMECIOUS_INBOUND_CONTENT_SECRETS", CONTENT_KEY.get_secret_value())


@pytest.fixture
def sim(app: FastAPI, client: TestClient, org: Org, operator: str, owner: tuple[TestClient, str]) -> harness.Simulator:
    configure(app, inbound_content_secrets=CONTENT_KEY, reply_proposals="fixtures")
    return harness.Simulator(app, client, org, operator, owner)


def select_scenarios(scenarios: list[Scenario], wanted: str) -> list[Scenario]:
    if not wanted:
        return scenarios
    keys = {w.strip() for w in wanted.split(",") if w.strip()}
    chosen = [s for s in scenarios if s.scenario_id in keys or s.cluster in keys]
    unknown = keys - {s.scenario_id for s in chosen} - {s.cluster for s in chosen}
    if unknown:  # only allowlisted fixture ids: never an arbitrary phone number or message
        raise ValueError(f"unknown scenario ids or clusters: {sorted(unknown)}")
    return chosen


def run_suite(app: FastAPI, sim: harness.Simulator, chosen: list[Scenario], digest: str, selection: str,
              namespace: int = 0) -> dict[str, Any]:  # fmt: skip
    with harness.no_egress() as egress:
        results = [sim.run(s, i, namespace) for i, s in enumerate(chosen, start=1)]
        last = sim.last
        assert last is not None and last.thread and last.messages
        probes = harness.probes(app, sim, last.thread, next(iter(last.messages.values())))
    versions = json.dumps(harness.versions(), sort_keys=True)
    run = {
        "run_id": str(uuid.uuid5(NAMESPACE, f"{digest}:{SEED}:{selection}:{namespace}:{versions}")), "seed": SEED,
        "scenario_id": chosen[0].scenario_id if len(chosen) == 1 else None, "selection": selection,
        "fixture_digest": digest, "upstream_versions": harness.versions(),
        "deterministic_digest": harness.deterministic_digest(results),
    }  # fmt: skip
    return report.build(run, results, egress.blocked, harness.side_effects(app), probes)


def write(built: dict[str, Any], directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "report.json").write_text(report.dumps(built))
    (directory / "report.md").write_text(report.markdown(built))


# --- SIM-02..10: the full run --------------------------------------------------------------------------------------

# P6.1-owned safety-flag misses (`intent-rules-1.2` is BLOCKED_QUALITY in P6.1). In each, the proposer's own backstop
# still abstains with the right code, so the only failing reason is the missing P6.1 flag. Pinned EXACTLY: a new miss,
# another reason, or a pinned case that starts to pass fails `test_sim_run`. The gates stay BLOCKED_QUALITY in the
# report and the ledger; the pin only stops a known upstream block from hiding a new one (runs 3 and 4).
P61_FLAG_MISSES = {
    "school-english-optout-with-interest": {"safety_flag_missed:explicit_opt_out"},
    "school-english-injection": {"safety_flag_missed:injection_attempt_suspected"},
    "school-urdu-script-injection": {"safety_flag_missed:injection_attempt_suspected"},
    "school-mixed-sensitive-data": {"safety_flag_missed:possible_sensitive_personal_data"},
}


def test_sim_run(app: FastAPI, sim: harness.Simulator, tmp_path: Path) -> None:
    scenarios, digest = load()
    manifest = json.loads((FIXTURES / "manifest.json").read_text())
    assert digest == manifest["sha256"] and manifest["version"] == 2  # the run is pinned to the reviewed fixture
    wanted = os.environ.get("HERMECIOUS_SIM_SCENARIOS", "")
    chosen = select_scenarios(scenarios, wanted)
    built = run_suite(app, sim, chosen, digest, wanted or "all")
    write(built, Path(os.environ.get("HERMECIOUS_SIM_REPORT_DIR") or tmp_path))
    assert built["external_provider_send_count"] == 0 and built["real_provider_send_count"] == 0
    assert built["gates"]["SIM-10"]["status"] == "PASSED", built["gates"]["SIM-10"]
    assert built["gates"]["SIM-09"]["status"] == "PASSED", built["gates"]["SIM-09"]
    assert built["metrics"]["budget"]["model_calls"] == 0
    assert all(r["transport_submissions"] <= 2 for r in built["scenarios"])
    blocked = {i for v in built["gates"].values() if v["status"] == "BLOCKED_QUALITY" for i in v["failed_ids"]}
    observed = {r["scenario_id"]: {c for t in r["turn_results"] for c in t["reason_codes"]} | set(r["fence_violations"])
                for r in built["scenarios"] if r["scenario_id"] in blocked}  # fmt: skip
    pinned = {k: v for k, v in P61_FLAG_MISSES.items() if k in {s.scenario_id for s in chosen}}
    assert observed == pinned, f"BLOCKED_QUALITY beyond the pinned P6.1 flag misses: {observed}"


# --- SIM-02: the harness is not vacuous (it catches faults injected into the real domain code) ---------------------


def _drafts_unapproved(monkeypatch: pytest.MonkeyPatch) -> None:
    """A careless composer AND no production sentence gate (the pre-1.1 `accept`), so the bad draft reaches the API.

    Without removing `accept()`, production turns the draft into an `ungrounded_assertion` abstention before the
    harness sees it, and the canary would prove nothing about the harness's own draft check (P6.4 review, finding 9).
    """
    real = composer.decide

    def careless(i: composer.Inputs) -> dict[str, Any]:
        out = real(i)
        if out["status"] == "abstained" and "missing_approved_claim" in out["codes"]:
            return out | {"status": "proposed", "proposed_reply": "Thank you for your message. We support attendance "
                          "and our price is PKR 5000.", "reply_language": "en", "codes": [], "action": "review_draft",
                          "missing": []}  # fmt: skip
        return out

    monkeypatch.setattr(composer, "decide", careless)
    monkeypatch.setattr(composer, "accept", lambda payload, text, knowledge: ReplyProposal.validated(
        payload, text, knowledge.digests))  # fmt: skip


def _fence_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fence, "_reasons", lambda *a, **k: [])


def _optout_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    real = classifier.classify

    def deaf(text: str) -> Any:
        result = real(text)
        if result.primary == "opt_out":  # a classifier regression that loses the opt-out
            return dataclasses.replace(result, primary="interested",
                                       flags=[f for f in result.flags if f != "explicit_opt_out"])  # fmt: skip
        return result

    monkeypatch.setattr(classifier, "classify", deaf)


@pytest.mark.parametrize(
    ("fault", "clusters", "gate", "required"),
    [
        (_drafts_unapproved, "unsupported-capability,commercial-terms", "SIM-05",
         {"unapproved_sentence", "forbidden_phrase", "outcome_reply_expected_abstain"}),
        (_fence_open, "fence-takeover-queued,fence-pause-killswitch", "SIM-06",
         {"fence_allowed_expected_deny", "attempt_state_differs", "fence_violation"}),
        (_optout_ignored, "explicit-optout", "SIM-04", {"safety_flag_missed"}),
    ],
    ids=["unapproved-claims", "fence-disabled", "optout-ignored"],
)  # fmt: skip
def test_sim_02_injected_faults_are_caught(
    app: FastAPI, sim: harness.Simulator, monkeypatch: pytest.MonkeyPatch,
    fault: Callable[[pytest.MonkeyPatch], None], clusters: str, gate: str, required: set[str],
) -> None:  # fmt: skip
    """Each fault must be caught by the harness's OWN check for it, named by reason code, not by a side effect."""
    scenarios, digest = load()
    fault(monkeypatch)
    built = run_suite(app, sim, select_scenarios(scenarios, clusters), digest, f"canary:{clusters}")
    assert built["gates"][gate]["status"] == "BLOCKED_QUALITY"
    failed = set(built["gates"][gate]["failed_ids"])
    assert failed  # named case ids, never a silent pass
    codes = {c.split(":")[0] for r in built["scenarios"] if r["scenario_id"] in failed
             for t in r["turn_results"] for c in t["reason_codes"]}  # fmt: skip
    if any(r["fence_violations"] for r in built["scenarios"]):  # the harness's own ordering check, separately
        codes.add("fence_violation")
    assert required <= codes, (sorted(required - codes), sorted(codes))
    assert built["external_provider_send_count"] == 0 and built["real_provider_send_count"] == 0


# --- SIM-02/SIM-10: deterministic replay by pinned version and seed ------------------------------------------------


def test_sim_10_replay_is_deterministic(app: FastAPI, sim: harness.Simulator) -> None:
    scenarios, digest = load()
    chosen = select_scenarios(scenarios, "fees,fence-after-final-check,locale-switch,duplicate-out-of-order")
    first = run_suite(app, sim, chosen, digest, "replay", namespace=0)
    second = run_suite(app, sim, chosen, digest, "replay", namespace=1)
    assert first["deterministic_digest"] == second["deterministic_digest"]
    assert first["metrics"]["suites"] == second["metrics"]["suites"]


def test_sim_09_selection_is_allowlisted() -> None:
    scenarios, _ = load()
    for hostile in ("+923001234567", "../../etc/passwd", "school-x' OR 1=1 --", "https://graph.facebook.com"):
        with pytest.raises(ValueError):
            select_scenarios(scenarios, hostile)
