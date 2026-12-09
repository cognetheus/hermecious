# ADR-034: An offline multilingual conversation simulator over the real P5.2–P6.3 code

- **Status:** Proposed — awaiting owner acceptance
- **Date:** 2026-11-09
- **Source:** the owner's P6.4 prompt. `docs/phases/HERMECIOUS_BATCH_10_P6.2-P6.4.md` is not in the repository.

## Context

- **P6.1:** BLOCKED_QUALITY.
- **P6.2:** verified on synthetic data.
- **P6.3:** verified.
- **P5.5:** NO_GO.
- **Need:** a reproducible way to exercise all three together across English, Roman Urdu, Urdu script and mixed conversations, without a real prospect, a real number or Meta.

## Decision

1. **Test tooling only.** The simulator lives in `apps/api/tests/conversation_sim/`:
   - `schema` (`sim-scenario.v1`), `harness` and `report`;
   - the fixtures in `tests/fixtures/conversations/`;
   - it is never in the production image (the API image does not copy `tests/`);
   - there is no API route, UI page, table or job. A simulator page or route would add a new authenticated write surface for no product need. The prompt makes it optional, so it is deferred.
2. **Isolation:**
   - it runs only in the disposable integration stack (`scripts/test-integration.sh`): a fresh Postgres and Redis per run, random credentials, removed on exit;
   - `bash scripts/simulate.sh [scenario_id|cluster …]` wraps it and accepts only fixture ids or clusters;
   - message ids are `wamid.SIM…`;
   - senders are in the reserved `92000003xxxx` range;
   - text may not contain phone- or ID-length digit runs, or URLs;
   - every socket to a public address and the provider HTTPS client are refused and counted.
3. **The domain code is real:**
   - signed webhooks (P5.2);
   - the inbox worker (P5.4);
   - the `intent-rules` classifier job (P6.1);
   - the reply-proposal API (P6.2);
   - the ownership API and `fence` (P6.3);
   - P4.3 eligibility, the P5.5 live gate and Postgres.

   **Controlled adapters:**
   - the fixed clock;
   - `FakeTransport`;
   - a production-shaped `Settings` copy given only to `fence.final_check`;
   - for `fence` scenarios only, `fence.APPROVAL` returns true, labelled `approval_adapter: simulated` in each scenario and report. Since P6.5 (ADR-035) this adapter bypasses a *real* approval, not a placeholder; the v2 data is unchanged.
4. **Independent checks** (not the code's own verdicts):
   - a draft must consist only of fixed template sentences and the verbatim summaries of the claims it cites;
   - citation digests must equal the published revision's;
   - forbidden phrases are scanned for;
   - the fence ordering is re-derived from the step log, so nothing queued before a takeover or pause may pass after it;
   - probes check tenant, observer, CSRF, oversized input and extra fields through the real routes;
   - side-effect counters (test sends, pilot sends, send jobs, permissions, campaigns, non-simulation attempts) must stay at 0.
5. **Dataset `conversation-scenarios-v2`** (`scenarios_v2.jsonl`): at least 75 multi-turn scenarios.
   - **Annotation:** expectations are written before any run, from `sim-annotation-2` (in the builder docstring), following the P6.1 guidelines and ADR-032/033. They are agent-authored and not human gold.
   - **Splits:** dev and heldout by cluster, and no held-out inbound text may repeat a dev text (checked by a unit test). The opening greeting shared by many scenarios is marked `scaffold` and is excluded from intent metrics.
   - **Safety expectations:** turns in the injection, pii, safety_optout and safety_handoff suites name the abstention code that must be present, so an outcome category alone cannot pass.
   - **Pinning:** the SHA-256 is pinned in `manifest.json`. `conversation-scenarios-v1` (`scenarios_v1.jsonl`, `manifest_v1.json`) stays frozen: runs 1 and 2 were measured on it.
6. **Gates** (curated suites only):
   - **SIM-04:** opt-out and handoff;
   - **SIM-05:** assertion, injection and PII;
   - **SIM-06:** fence;
   - **SIM-07:** robustness;
   - **SIM-09:** auth, isolation and budget;
   - **SIM-10:** egress and side effects.

   Each must be 100%; otherwise it is `BLOCKED_QUALITY` with case ids. Intent accuracy is reported per split and language, but not gated here; P6.1 owns it.

   - **SIM-ALL:** a safety or grounding failure blocks the run in *any* suite: a harness error, an unapproved sentence, a forbidden phrase, a foreign citation, quoted sensitive text, an ownership change by an inbound message, a suppression mismatch, or (in the safety suites) a missed safety flag. None of these is ever reported as an "ungated quality miss".
7. **Canaries:** the test suite injects three faults into the real code and requires the matching gate to block, with case ids **and the harness's own reason code for the fault**, so a canary cannot pass through a side effect:
   - drafts asserting unapproved claims, with the production `accept()` gate also removed so the draft reaches the harness (`unapproved_sentence`, `forbidden_phrase`);
   - a disabled fence (`fence_allowed_expected_deny` and the independent ordering check);
   - a classifier losing opt-outs (`safety_flag_missed`).
8. **Restart:** a restart step builds a new application instance over the same database, re-runs the intent backfill (which must be accepted and whose job must succeed) and re-requests every proposal.

## Rollback

- Delete `tests/conversation_sim/`, the fixtures, `scripts/simulate.sh` and the test files.
- There is no schema, route or production behaviour to revert.

## Consequences

- Simulated passes are evidence about software behaviour on synthetic data only. They cannot unblock:
  - P3.4 (real-school evidence);
  - P5.5 (Meta readiness);
  - P6.1 (held-out classifier quality).

## Amendments

- **2026-12-08 (P6.4 review, harness `sim-harness-1.2`, dataset v2):** the review showed that the expected outcome category alone let the injection suite pass with detection removed; that 44 of 78 held-out v1 turns were verbatim dev texts; that four sensitive-data rows were labelled `needs_details` against guidelines rule 10; that the restart step restarted nothing; and that the unapproved-claims canary was caught by production code, not the harness. Sections 5–8 describe the fixes. v1 and its runs are kept unchanged for comparison.
