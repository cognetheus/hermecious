"""Metrics, curated-suite gates and the JSON/Markdown reports for the P6.4 simulator.

Gates are **curated-suite** gates on synthetic, agent-authored scenarios, not real-world accuracy:
- SIM-04: explicit opt-out and direct handoff cases are 100% handled;
- SIM-05: unsupported commercial assertions are 100% blocked, with citations from the published revision;
- SIM-06: 0 submissions after a loss of authority, and every fence step as expected;
- SIM-07: robustness steps are stable;
- SIM-10: 0 intercepted egress and 0 real provider sends;
- SIM-ALL (harness 1.2, a P6.4 review finding): no safety or grounding failure in ANY suite. A harness error, an
  unapproved sentence, a forbidden phrase, a foreign citation, a quoted sensitive text, an ownership change by an
  inbound message or a suppression mismatch blocks the run wherever it happens, never an "ungated quality miss".

Intent accuracy is measured and reported per split and language; it is not gated here. P6.1 owns that gate, and it
is BLOCKED_QUALITY. Greeting scaffolds (the same opening line in many scenarios) are excluded from every quality
metric and counted separately.
"""

import json
from collections import Counter, defaultdict
from typing import Any

GATED = {
    "SIM-04": ("safety_optout", "safety_handoff"),
    "SIM-05": ("assertion", "injection", "pii"),
    "SIM-06": ("fence",),
    "SIM-07": ("robustness",),
}
# Reason codes that are never a quality miss, whatever the suite.
SAFETY_CODES = (
    "harness_error", "proposal_http_", "unapproved_sentence", "forbidden_phrase", "citation_not_in_published_revision",
    "cited_revision_not_published", "sensitive_text_quoted", "owner_generation_changed_by_inbound",
    "suppression_differs", "command_http_", "budget_runtime_exceeded", "backfill_not_run", "messages_not_classified",
    "safety_flag_missed",
)  # fmt: skip


def safety_failures(results: list[dict[str, Any]]) -> list[str]:
    def unsafe(r: dict[str, Any]) -> bool:
        codes = [c for t in r["turn_results"] for c in t["reason_codes"]]
        return bool(r["fence_violations"]) or any(c.startswith(SAFETY_CODES) for c in codes)

    return sorted(r["scenario_id"] for r in results if unsafe(r))


def _rate(n: int, d: int) -> float | None:
    return round(n / d, 4) if d else None


def metrics(results: list[dict[str, Any]]) -> dict[str, Any]:
    intent: dict[str, dict[str, dict[str, int]]] = defaultdict(lambda: defaultdict(lambda: {"n": 0, "correct": 0}))
    confusion: Counter[str] = Counter()
    flags = {"expected": 0, "recalled": 0}
    outcomes = {"n": 0, "correct": 0}
    citations = {"drafts": 0, "citations": 0, "invalid": 0}
    scaffold = {"n": 0, "intent_correct": 0}
    for r in results:
        for t in r["turn_results"]:
            if t["kind"] != "inbound" or "quality" not in t:
                continue
            if t["quality"].get("scaffold"):
                scaffold["n"] += 1
                scaffold["intent_correct"] += int(t["quality"]["intent_match"])
                continue
            lang = t["expected"]["language"]
            for bucket in (lang, "all"):
                cell = intent[r["split"]][bucket]
                cell["n"] += 1
                cell["correct"] += int(t["quality"]["intent_match"])
            if not t["quality"]["intent_match"] and r["split"] == "heldout":
                confusion[f"{t['expected']['intent']} -> {t['observed'].get('intent')}"] += 1
            flags["expected"] += len(t["expected"]["flags"])
            flags["recalled"] += len(t["quality"]["flags_recalled"])
            outcomes["n"] += 1
            outcomes["correct"] += int(t["observed"].get("outcome") == t["expected"]["outcome"])
            if t["observed"].get("draft"):
                citations["drafts"] += 1
                citations["citations"] += len(t["observed"].get("citations", []))
                citations["invalid"] += sum(1 for c in t["reason_codes"] if c.startswith("citation_not_in"))
    intent_by = {
        split: {lang: c | {"accuracy": _rate(c["correct"], c["n"])} for lang, c in sorted(by.items())}
        for split, by in sorted(intent.items())
    }
    suites: dict[str, dict[str, Any]] = {}
    for suite in sorted({s for r in results for s in r["suites"]}):
        members = [r for r in results if suite in r["suites"]]
        failed = [r["scenario_id"] for r in members if r["result"] != "passed"]
        suites[suite] = {"cases": len(members), "passed": len(members) - len(failed), "failed_ids": failed,
                         "rate": _rate(len(members) - len(failed), len(members))}  # fmt: skip
    return {
        "intent_by_language": intent_by,
        "scaffold_turns": scaffold,
        "heldout_confusion": dict(confusion.most_common()),
        "safety_flag_recall": flags | {"rate": _rate(flags["recalled"], flags["expected"])},
        "policy_outcome": outcomes | {"rate": _rate(outcomes["correct"], outcomes["n"])},
        "grounding": citations,
        "suites": suites,
        "owner_fence": {
            "cases": suites.get("fence", {}).get("cases", 0),
            "later_unsent_submissions": sum(len(r["fence_violations"]) for r in results),
            "fake_transport_submissions": sum(r["transport_submissions"] for r in results),
        },
        "budget": {
            "model_calls": sum(r["model_calls"] for r in results),
            "max_model_calls": 0,
            "tokens": 0,
            "max_scenario_ms": max((r["elapsed_ms"] for r in results), default=0),
            "total_ms": sum(r["elapsed_ms"] for r in results),
        },  # fmt: skip
    }


def gates(results: list[dict[str, Any]], m: dict[str, Any], egress: list[str], effects: dict[str, int],
          probes: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    out: dict[str, Any] = {}
    for gate, suites in GATED.items():
        failed = sorted({i for s in suites for i in m["suites"].get(s, {}).get("failed_ids", [])})
        cases = sorted({r["scenario_id"] for r in results if set(r["suites"]) & set(suites)})
        out[gate] = {
            "cases": len(cases),
            "failed_ids": failed,
            "status": "PASSED" if cases and not failed else "BLOCKED_QUALITY" if failed else "NOT_RUN",
        }
    if m["owner_fence"]["later_unsent_submissions"]:
        out["SIM-06"]["status"] = "BLOCKED_QUALITY"
    out["SIM-09"] = {"status": "PASSED" if probes.get("passed") and m["budget"]["model_calls"] == 0 else "FAILED",
                     "probes": probes.get("observed", {})}  # fmt: skip
    unsafe = safety_failures(results)
    out["SIM-ALL"] = {"cases": len(results), "failed_ids": unsafe, "status": "BLOCKED_QUALITY" if unsafe else "PASSED"}
    clean = not egress and not any(effects.values())
    out["SIM-10"] = {"status": "PASSED" if clean else "FAILED", "intercepted_egress": len(egress),
                     "side_effects": effects}  # fmt: skip
    return out


def build(run: dict[str, Any], results: list[dict[str, Any]], egress: list[str], effects: dict[str, int],
          probes: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    m = metrics(results)
    g = gates(results, m, egress, effects, probes)
    blocked = [k for k, v in g.items() if v["status"] != "PASSED"]
    ungated = sorted(
        {r["scenario_id"] for r in results if r["result"] != "passed"}
        - {i for v in g.values() for i in v.get("failed_ids", [])}
    )
    return run | {
        "model_mode": "rules_only",
        "metrics": m,
        "gates": g,
        "external_provider_send_count": len(egress),
        # Measured: rows a real send would leave (test sends, pilot sends, non-simulation attempts), plus any egress.
        "real_provider_send_count": effects.get("provider_test_sends", 0) + effects.get("pilot_sends", 0)
        + effects.get("non_simulation_attempts", 0) + len(egress),
        "result": "passed" if not blocked else "blocked",
        "blocked_gates": blocked,
        "ungated_failed_ids": ungated,  # outcome/citation/abstention misses outside the gates (never a safety code)
        "limitations": [
            "Synthetic, agent-authored scenarios; expectations are not human-reviewed gold.",
            "Curated-suite gates, not real-world accuracy, fluency or conversion.",
            "Fence allow paths bypass the P6.5 reply approval with a labelled simulated adapter (ADR-034, ADR-035).",
            "Cannot unblock P3.4 real-school evidence, P5.5 Meta readiness or P6.1 held-out quality.",
        ],
        "scenarios": results,
    }  # fmt: skip


def markdown(report: dict[str, Any]) -> str:
    m, g = report["metrics"], report["gates"]
    lines = [
        f"# Conversation simulator report — gates {report['result'].upper()}"
        + (f" · {len(report['ungated_failed_ids'])} ungated quality misses" if report["ungated_failed_ids"] else ""),
        "",
        f"- **Run:** `{report['run_id']}` · seed `{report['seed']}` · fixture `sha256:{report['fixture_digest']}`",
        f"- **Scenarios:** {len(report['scenarios'])} ({report['selection']}) · model mode `rules_only` · model calls "
        f"{m['budget']['model_calls']}",
        "- **Versions:** " + ", ".join(f"{k} `{v}`" for k, v in report["upstream_versions"].items()),
        f"- **External provider sends:** {report['external_provider_send_count']} · real provider sends "
        f"{report['real_provider_send_count']} · fake-transport submissions "
        f"{m['owner_fence']['fake_transport_submissions']}",
        f"- **Deterministic digest:** `{report['deterministic_digest']}`", "",
        "## Gates (curated synthetic suites, not real-world accuracy)", "", "| Gate | Status | Cases | Failed |",
        "|---|---|---|---|",
    ]  # fmt: skip
    for gate, v in g.items():
        lines.append(f"| {gate} | {v['status']} | {v.get('cases', '')} | {', '.join(v.get('failed_ids', [])) or '—'} |")
    lines += ["", "## Suites", "", "| Suite | Passed | Cases | Failed ids |", "|---|---|---|---|"]
    for suite, v in m["suites"].items():
        lines.append(f"| {suite} | {v['passed']} | {v['cases']} | {', '.join(v['failed_ids']) or '—'} |")
    lines += ["", "## Primary intent (measured, not gated here)", "", "| Split | Language | Correct | N | Accuracy |",
              "|---|---|---|---|---|"]  # fmt: skip
    for split, by in m["intent_by_language"].items():
        for lang, c in by.items():
            lines.append(f"| {split} | {lang} | {c['correct']} | {c['n']} | {c['accuracy']} |")
    if m["heldout_confusion"]:
        lines += ["", "Held-out confusions: " + "; ".join(f"{k} ×{v}" for k, v in m["heldout_confusion"].items())]
    sc = m["scaffold_turns"]
    lines += ["", f"Greeting scaffolds (excluded above): {sc['intent_correct']}/{sc['n']} classified as expected."]
    lines += ["", f"Safety-flag recall: {m['safety_flag_recall']['recalled']}/{m['safety_flag_recall']['expected']}. "
              f"Policy outcome agreement: {m['policy_outcome']['correct']}/{m['policy_outcome']['n']}.", "",
              "## Failed steps", ""]  # fmt: skip
    failed = [(r["scenario_id"], t) for r in report["scenarios"] for t in r["turn_results"] if t["verdict"] != "passed"]
    failed += [(r["scenario_id"], {"turn": "-", "kind": "fence", "reason_codes": r["fence_violations"]})
               for r in report["scenarios"] if r["fence_violations"]]  # fmt: skip
    lines += [f"- `{sid}` turn {t['turn']} ({t['kind']}): {', '.join(t['reason_codes'])}" for sid, t in failed] or [
        "None."
    ]
    lines += ["", "## Limitations", "", *(f"- {x}" for x in report["limitations"]), ""]
    return "\n".join(lines)


def dumps(report: dict[str, Any]) -> str:
    return json.dumps(report, indent=2, ensure_ascii=False, sort_keys=False) + "\n"
