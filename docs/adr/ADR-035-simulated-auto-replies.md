# ADR-035: Simulated auto-replies behind a reply approval and an owner kill switch

- **Status:** Proposed — awaiting owner acceptance
- **Date:** 2026-12-09
- **Source:** the owner's P6.5 prompt and the P6.5 implementation plan (Design A, "safety-first minimal").
- **Builds on (all still Proposed):** ADR-031 (intent observations), ADR-032 (reply proposals), ADR-033 (ownership and the dispatch fence), ADR-034 (conversation simulator).

## Context

- **P6.1:** BLOCKED_QUALITY. The runtime classifier is `intent-rules-1.3`; only `intent-rules-1.2` has a blind measurement (macro-F1 0.815, opt-out recall 7/14). Version 1.3 is unmeasured.
- **P6.2:** verified on synthetic data. **P6.3:** verified. **P6.4:** stopped for owner review.
- **P5.5:** NO_GO. `HERMECIOUS_LIVE_OUTBOUND_ENABLED` is false and `release.live_gate` denies outside production.
- Until now `fence.APPROVAL` was a placeholder that always returned false, so every attempt was denied with `reply_not_approved`.
- P6.5 asks for eligible auto-replies behind an approval threshold and a kill switch. Nothing may be sent for real.

## Decision

1. **A real reply approval replaces `fence.APPROVAL`** (`dispatch-fence-1.3`). The fence calls `APPROVAL(ApprovalQuery(db, org, proposal, attempt, owner, settings, now))`. It stays a single-argument callable, so the existing test seams keep working. `autoreply.service.approved` takes a transaction-scoped shared advisory lock on the org's control, then reads the control, the receipts and the facts fresh. Every failure still maps to the one fence reason `reply_not_approved`; the fence reason order is unchanged.
2. **Three append-only tables (migration 0034):**
   - `auto_reply_controls`: an owner-signed, per-org, expiring control (at most 30 days) with an intent allowlist (a subset of six draftable intents; a CHECK makes `opt_out`, `human_request`, `abusive` and `ambiguous` impossible), a threshold (`human_each` | `policy_low_risk`), caps (1..3 per thread, 1..20 per org, per 24 h), and the classifier, composer and policy versions it is bound to. A disable row carries no settings. There is no row by default, so nothing is eligible.
   - `reply_approvals`: receipts, P4.4 style. Status is computed on every read. A `human` receipt (owner or operator, interactive, four-eyes: the approver is not the draft's requester; expires in 24 h) or a `policy` receipt (written by the job only under `policy_low_risk`; expires in 15 min). Each is bound to the control row, the owner generation, the content digest, the input digest, the contact and the connection. Every receipt is `simulation_only`.
   - `auto_reply_outcomes`: a text-free trail of what each job run decided (`disabled`, `skipped`, `denied`, `accepted`, `rejected`, `indeterminate`, `conflict`, `stranded`) with reason codes only.
3. **A fixed low-risk predicate** (`auto-reply-policy-1.0`, `app/autoreply/policy.py`), necessary under both thresholds. Configuration cannot loosen it. It fails on any of 17 codes: not proposed, abstained, escalates, not current, observation missing or superseded, version mismatch (classifier or composer), requires human review, confidence not `high`, any safety flag, any secondary intent, intent mismatch, intent not in the allowlist, a `corrected` intent review, no contact, or a contact whose account is not fixture-only.
4. **The job `conversation.auto_reply` v1** (`max_attempts=1`, development and test only). It is enqueued only when the flag is `simulation`, reply proposals are `fixtures`, and a usable control exists. It runs `fence.enqueue` → `fence.final_check` → `fence.submit` with `SimulationTransport`, which refuses production settings and makes no network call. `app/autoreply` imports no provider transport, egress or simulation module.
5. **Kill switches.** `HERMECIOUS_AUTO_REPLIES` (default `off`; refused at startup in production, with a provider mode, or without fixture-only reply proposals). An interactive disable of the control (anyone with MUTATE; enable is owner-only) takes effect without a restart: it is linearized against `final_check` by the exclusive advisory lock, and a second transaction cancels queued P6.5 attempts with `auto_reply_disabled`. Control expiry, the outreach kill switch, P6.3 takeovers, the live gate and the registry's environment list all deny independently.
6. **Machine steps write no `action_audits` rows** under a person's name. The receipts and outcomes are the record. Human approve, enable and disable are audited as the person.
7. **No UI controls.** The web shows the state label and a read-only approval line. Approve, enable and disable are API-only in 1.0.

## Consequences

- **Verified on fakes only.** The best reachable status is a simulation transport plus a production-shaped `Settings` copy handed only to `fence.final_check`. In any real deployment `release.live_gate` denies, and production refuses the flag at startup.
- **Restart truth.** The env stops take effect on restart. Only the DB control acts immediately.
- **Post-fence window.** An attempt that passed `final_check` before a disable committed is not recalled (ADR-033). The ownership view marks it `submitted_before_disable`. The transport is simulation-only, so the consequence is nil.
- **Stranded `submitting`.** If the job fails between the `final_check` commit (the fence point) and the submit claim, the attempt stays `submitting` (outcome `stranded`). If the transport fails after the claim, the attempt is already `indeterminate` (outcome `indeterminate`), because `fence.submit` commits the claim `submitting -> indeterminate` before it calls the transport. Neither is ever resubmitted, and there is no recovery path in 1.0.
- **One attempt per inbound message.** Once any dispatch attempt (any state) exists for a draft, or for any other draft of the same inbound message, no draft of that message is approved or attempted again (`draft_already_attempted`, `inbound_already_attempted`). This matters because `generate()` appends a new draft row with a new id whenever its inputs change (another offer, a new offer or knowledge revision, a new intent observation), so a guard keyed only to the draft would let a regenerated draft answer the same message twice. The guard is enforced by the job's pre-check, by the approve pre-check, and inside the approval itself (`status()`), so `final_check` also denies a concurrent race between two drafts of one message. A new reply needs a new inbound message.
- **An approval whose job ended without an attempt.** The job is never retried (`max_attempts=1`). If it died (for example, its lease expired) before `fence.enqueue`, no attempt exists and the receipt is still valid. Re-approval is refused (`already_approved`) while a `conversation.auto_reply` job for the draft is pending, waiting to retry or running; once none is, a new approval (a new seq and a new job) is accepted. The fixed per-draft attempt key still allows at most one attempt.
- **Truthful outcome codes.** If a valid receipt commits between the policy job's unlocked status read and `grant_policy` (for example, a concurrent human approval), the job records `skipped ["already_approved"]`; `threshold_requires_human` is used only for a policy receipt under a control whose threshold is not `policy_low_risk`. With the flag off, the job records `disabled` without building a transport.
- **Fail-closed versions.** A bump of `CLASSIFIER_VERSION` or `COMPOSER_VERSION` invalidates every enabled control (`policy_version_changed`) until the owner re-enables it.
- **Binding.** For P6.5 attempts the receipt binds purpose, contact and connection (`binding_mismatch`). Other future callers of `fence.enqueue` remain responsible for their own binding.

## Open owner decisions (not self-approved; shipped default in italics)

1. Accept this ADR, and confirm P6.5 may build on the Proposed ADR-031..034. *Not accepted; the ceiling is "verified on fakes".*
2. Which intents, if any, are low-risk. *No control row; nothing is eligible.*
3. Whether `policy_low_risk` may ever be enabled, and on what evidence (INTENT-07 and INTENT-08 for the exact classifier version). *Default threshold `human_each`.*
4. Four-eyes. *On; it blocks single-operator orgs.*
5. TTLs and bounds: human receipt 24 h, policy receipt 15 min, control at most 30 days, caps 1..3 per thread and 1..20 per org. *Caps 1 and 1; 7-day control.*
6. Attribution: machine receipts and outcomes are not in `action_audits`. *As shipped; alternative is a system-audit path.*
7. Disable also cancels queued attempts. *Implemented: yes.*
8. `intent_reviews`: `corrected` denies (a read ADR-031 §4 did not anticipate). Whether `confirmed` should ever be required. *Not implemented.*
9. System-origin proposals (auto-generation on inbound). *Not in 1.0.*
10. Real inbound: needs a P6.1 sign-off for the exact classifier version, a new mode, P5.5 GO and a real transport ADR. *Absent and forbidden.*
11. Recovery for a stranded `submitting` attempt. *Not in 1.0; terminal.*
12. Re-approval after re-release, or after the approval's job ended, when no attempt exists. *Allowed via a new seq (not while the draft's job is still pending or running).*
13. UI controls (approve, enable, halt buttons). *API-only; adding them changes the e2e button pins deliberately.*
14. Accountable human for `service_reply` eligibility is `contact.created_by`, not the approver. *Accepted as-is pending the owner.*
15. The job-name pin amendment (`reply` in `conversation.auto_reply`) and the three new routes in the route allowlists.

## Rollback

Set `HERMECIOUS_AUTO_REPLIES=off` (the default) and restart, or disable the control. To remove the mechanism, downgrade migration 0034 (it drops the three tables) and restore the placeholder `fence.APPROVAL`; no other table changes.
