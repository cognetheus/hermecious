# WhatsApp Cloud API contract (Batch 08)

Decision records: [ADR-026](../adr/ADR-026-whatsapp-cloud-api-adapter.md) (P5.1). P5.2 and P5.3 extend this file. Code: `apps/api/app/whatsapp/`.

> **Production outreach is off by default.** No job or campaign dispatches a WhatsApp message. Two owner-confirmed routes can send, each behind its own gates:
> - **P5.3** `POST …/test-sends/{id}/confirm`: an approved template to an allowlisted, consented *test* recipient, in `contract_test` or `provider_test` only ([ADR-028](../adr/ADR-028-owner-confirmed-test-send.md)).
> - **P5.5** `POST /api/v1/release/whatsapp/pilot-sends/{id}/confirm`: only behind the deploy-time live gate and an active pilot authorization ([ADR-030](../adr/ADR-030-production-go-no-go-and-pilot-gate.md)).
>
> `HERMECIOUS_LIVE_OUTBOUND_ENABLED=true` refuses to start unless the environment and WhatsApp mode are both `production`, a build SHA is set, and a named approver with a timezone-aware, non-future approval time is configured.

## P5.1 types (`whatsapp-contracts-1.0`)

All types are strict: unknown fields are refused and every time is timezone-aware UTC.

| Type | Key fields | Notes |
|---|---|---|
| `SendIntent` | `operation_id, organization_id, provider_connection_id, purpose, recipient_ref, kind, template_name, template_language, template_components, draft_revision_digest, approval_id, policy_revision, created_at_utc, idempotency_key` | There is no phone or URL field. Parameters are plain text only |
| `SendResult` | `outcome` (`accepted`, `definitive_rejected` or `indeterminate`), `provider_message_id`, `provider_message_status`, `provider_error_code`, `error_class`, `retriable` | `accepted` ≠ delivered |
| `DeliveryUpdate`, `IncomingMessage` | Webhook observations | Bounded contract types (printable provider ids ≤256 chars, digit phone ids, a 64-hex keyed sender digest, a sha256 dedupe key). Not emitted today: the P5.2 inbox stores the normalizer's `webhook.Item` instead |
| `TemplateDescriptor` | `waba_id, template_id, name, language, category, provider_status, components_digest, body/header_parameter_count, fetched_at_utc, source` | The provider's strings are stored as returned |
| `ProviderConnectionView` | `connection_id, organization_id, waba_id, phone_number_id, graph_version, mode, enabled, credential_ref` | IDs are digits only |

### Error classes

- `validation`, `authn`, `authz`, `policy_denied`;
- `provider_bad_request`, `provider_auth`, `provider_quota`, `provider_transient`, `provider_uncertain`;
- `webhook_signature`, `webhook_unmapped`, `payload_invalid`;
- `storage_unavailable`, `concurrency_conflict`, `unknown`.

### Graph error mapping (send)

| Response | Class | Retriable |
|---|---|---|
| 401, 403, or codes 10/190/200 | `provider_auth` | no |
| 429, or codes 4/17/32/613/80007/130429/131048/131056 | `provider_quota` | yes |
| 502 or 504 (any body), or another 5xx without a readable Graph `error.code` | `indeterminate` (`provider_uncertain`): a gateway may have forwarded the send | **never resent** |
| Other 5xx with a Graph error code | `provider_transient` | yes |
| Other 4xx | `provider_bad_request` | no |
| Malformed or oversized 2xx (including a `messaging_product` other than `whatsapp`), or a timeout or reset after the write | `indeterminate` (`provider_uncertain`) | **never resent** |
| Connection failed before the write | `definitive_rejected` (`provider_transient`) | yes |

Read-only calls (the template catalog and `health_check`) have no side effect, so an unreadable 5xx there is reported as `provider_transient`. `health_check` is a `GET /{version}/{phone_number_id}?fields=id` that returns only `ok`, an error class and Graph's numeric code (or a fixed egress reason); an egress-policy refusal is `policy_denied`.

Templates are `supported` only when every `{{…}}` placeholder in the BODY and HEADER is positional (`{{1}}`) and any reported `parameter_format` is `POSITIONAL`. A named placeholder (`{{first_name}}`) cannot be filled by this contract, so such a template is never usable for a send.

## P5.2 webhook ([ADR-027](../adr/ADR-027-signed-webhook-inbox.md))

| Request | Result |
|---|---|
| `GET …/webhook?hub.mode=subscribe&hub.verify_token=<token>&hub.challenge=<1-128 [A-Za-z0-9_-]>` | 200 `text/plain` challenge, otherwise a bodyless 403 |
| `POST …/webhook` with a valid `X-Hub-Signature-256`, JSON, ≤256 KiB | 200 `{"status":"received","accepted":n}` after a durable commit |
| Bad or missing signature | 401 `webhook_signature` (nothing stored) |
| App secret unset / storage down | 503 `webhook_not_configured` / `storage_unavailable` (Meta retries) |
| Wrong content type / too large | 415 / 413 |
| Body not fully received within 10 s | 408 `payload_invalid` (nothing stored) |
| Signed but foreign, malformed (including out-of-range timestamps, deep nesting or over-long integers) or unmapped | 200, recorded as a quarantined envelope or quarantined item (no tenant data). One bad item never loses its siblings |
| A disabled connection, or one whose phone or mode no longer matches the configuration | 200, `webhook_unmapped` (nothing stored for it) |

A signed STOP whose item is quarantined for its timestamp (missing, invalid, future or stale) still creates the P4.3 `opt_out` suppression at receive (audited with source `whatsapp_inbound_stop_quarantined`). Nothing else about that item is applied.

**Projected statuses:** the projection is recomputed from every observation of the message, ordered by provider timestamp (ties: `sent`, `delivered`, `read`, `failed`), so it does not depend on arrival or processing order. `sent` → `delivered` → `read` (never downgraded). `failed` before delivery becomes `failed`; after delivery it is flagged `failed_after_delivered`. A success after `failed` is flagged `success_after_failed`.

## P5.3 test send ([ADR-028](../adr/ADR-028-owner-confirmed-test-send.md))

All routes are under `/api/v1/integrations/whatsapp`. They need a session, and CSRF on POST. Request bodies reject unknown fields with 422.

| Route | Roles | Result |
|---|---|---|
| `GET /connection` | all | mode, Graph version, bound (masked phone ID), matches configuration, kill switch, `live_outbound_enabled: false` |
| `POST /connection/bind` | owner | binds the configured IDs; 409 when the phone is bound to another organization, this organization is bound to another phone, or a concurrent bind won |
| `GET /templates` | all | Meta's catalog: status and category as returned, `fresh` (≤15 min), `usable_for_test` |
| `POST /templates/sync` | owner | reads Meta (paginated, ≤10 pages); missing templates become `NOT_RETURNED`; 409 outside test modes |
| `GET /test-recipients` | all | masked; consent details are hidden from observers |
| `POST /test-recipients` | owner | `{address, label, consent_statement}`: 422 `NOT_ALLOWLISTED`, 409 for a sourced contact or a suppressed number |
| `POST /test-recipients/{id}/revoke` | owner | final |
| `POST /test-sends` | owner, operator | `{recipient_id, template_id, parameters[], idempotency_key}` → 201 preview with a one-time `confirmation_nonce`; a replay returns 200 without a nonce; a changed payload returns 409 |
| `POST /test-sends/{id}/confirm` | owner | `{preview_digest, confirmation_nonce}` → one Graph call; 409 `test send denied: <reason>`; a replay returns `replayed: true` |
| `POST /test-sends/{id}/cancel` | owner, operator | only while `awaiting_confirmation` |
| `POST /test-sends/{id}/mark-indeterminate` | owner | only for a `reserved` row older than 2 minutes |
| `GET /test-sends`, `GET /test-sends/{id}` | all | observers get `{id, state, delivery, created_at, real_message, label}` only |

**States:** `awaiting_confirmation` → `reserved` → `provider_accepted` | `definitively_rejected` | `indeterminate`. A preview can also end as `denied`, `expired` or `cancelled`.

**Delivery** (separate from the state): `accepted_unknown_delivery` until a signed webhook shows `sent`, `delivered`, `read` or `failed`. The value never regresses.

**Denial reasons:**
- `not_test_mode`, `test_outbound_disabled`;
- `connection_mismatch`, `connection_changed`;
- `recipient_revoked`, `recipient_not_allowlisted`, `recipient_suppressed`, `recipient_is_sourced_contact`;
- `daily_cap_reached`;
- `template_check_failed_<error_class>`, `template_changed`.

## P5.4 read-only inbox ([ADR-029](../adr/ADR-029-read-only-inbox-and-sealed-inbound-text.md))

All routes are under `/api/v1/inbox/whatsapp`. Only owners and operators can use them; observers get 403. Every response carries `Cache-Control: private, no-store`.

| Route | Result |
|---|---|
| `GET /threads?cursor=&limit≤50` | `{items: [{id, party: {type, label, address (masked), conflict, suppressed, environment}, last_activity_at, unread, last_inbound_seq, reviewed_through_seq, reviewed_at, version}], next_cursor}`. Newest activity first; keyset paging. A bad cursor or limit → 422 |
| `GET /threads/{id}?before=&limit≤100` | `{thread, entries, before_cursor, read_only: true}`. Entries are in chronological order |
| `POST /threads/{id}/review` | `{through_seq}` → `{reviewed_through_seq, version, changed}`. Monotonic and clamped; audited once |
| `POST /rebuild` (owner) | 202 `{job_id}`: the `inbox.rebuild` job recomputes threads from the source tables |

`last_inbound_seq`, `reviewed_through_seq` and an inbound entry's `seq` are positions in the thread's projection order (1, 2, 3, ...), not P5.2 arrival numbers. A message that is projected after a review always gets a higher position, so it stays unread (migration 0033).

**Entry shapes:**
- **inbound:** `{type: "inbound", id, at, seq, kind, text|null, content, truncated, stop_signal, provenance: "verified_inbound"}`. `content` is one of `available`, `not_retained`, `expired`, `unreadable`, `not_text` or `empty` (a text message whose payload had no text, or a non-string body).
- **test outbound:** `{type: "test_outbound", id, at, state, template, provider_message_id, error_class, delivery, statuses[{status, at, error_code, provenance: "signed_webhook"}], provenance: "provider_test"}`.

## P5.5 production go/no-go ([ADR-030](../adr/ADR-030-production-go-no-go-and-pilot-gate.md))

All routes are under `/api/v1/release/whatsapp`. Only owners and operators can read them; observers get 403. Every response carries `private, no-store`. Request bodies reject unknown fields with 422.

| Route | Roles | Result |
|---|---|---|
| `GET /readiness` | owner, operator | latest assessment, attestations, authorizations, `live_gate` (`open` or a reason), banner, acknowledgement text |
| `POST /readiness/evaluate` | owner | 201 immutable assessment `{status: no_go\|blocked_external\|ready_for_operator_review, checks[], digest, expires_at, grants_sending: false}` |
| `POST /attestations` | owner | `{kind, statement (20–1000), evidence_ref (10–500)}` |
| `POST /catalog/sync` | owner | read-only Meta catalog for the production connection (production mode only) |
| `POST /pilot` | owner | `{assessment_id, acknowledgement (exact), purpose, max_per_day ≤3, days ≤14}`. Needs a fresh ready assessment whose digest still matches; another tenant's id → 404 |
| `POST /pilot/{id}/pause\|resume\|revoke` | owner | pause reasons: `human_takeover`, `quality_alert`, `investigation`, `opt_out_review`. Revoke is final |
| `POST /pilot-sends` | owner, operator | `{draft_id, parameters[], idempotency_key}` → a non-sending preview with a one-time `confirmation_nonce` |
| `POST /pilot-sends/{id}/confirm` | owner | `{preview_digest, confirmation_nonce, recipient_number}` → at most one Graph call; 409 `pilot send denied: <reason>`; a replay returns `replayed: true` |
| `POST /pilot-sends/{id}/cancel`, `/mark-indeterminate` | owner, operator / owner | as for P5.3 |

**Denial reasons:**
- `not_production_environment`, `not_production_mode`, `live_outbound_disabled`;
- `pilot_<pause reason>`, `pilot_not_active`;
- `connection_mismatch`, `connection_changed`;
- `daily_cap_reached`, `readiness_invalidated`, `approval_stale`;
- `eligibility_<deny|defer>:<codes>`;
- `template_check_failed_<class>`, `template_changed`;
- `stopped_before_send`.

## P6.1 intent observations ([ADR-031](../adr/ADR-031-intent-observations-for-human-review.md))

**Timeline:** each inbound entry from `GET /api/v1/inbox/whatsapp/threads/{id}` carries `intent`. It holds either the newest `intent.v1` observation for the current classifier version, or `null`. The observation contains:
- `primary_intent`, `secondary_intents`, `safety_flags`, `language`;
- `evidence[{start, end, text, reason}]`, `confidence`, `requires_human_review`;
- `recommended_action` (read-only), `reason_codes`;
- `classifier_version`, `rules_version`, `model_version: null`, `prompt_version: null`, `classified_at`;
- `observation_id`, `review`, `notice`.

| Route | Roles | Result |
|---|---|---|
| `POST /api/v1/inbox/whatsapp/messages/{message_id}/intent-review` | owner, operator (CSRF) | `{observation_id, decision: confirmed\|corrected, corrected_primary?, note?}` → 201. A correction equal to the label → 409; an unknown label → 422; another tenant's message → 404 |
| `POST /api/v1/inbox/whatsapp/intent/backfill` | owner | 202 `{job_id}`: the `intent.classify` job classifies signed inbound messages without an observation for the current version |

## Audit additions (2026-11-03)

| Route | Roles | Result |
|---|---|---|
| `POST /api/v1/integrations/whatsapp/inbox/requeue` | owner | `{requeued: n}`: parked (`failed`) inbound items back to `pending` (at most 1,000). A processing job is enqueued whenever any item is `pending`, so a backlog left by a pause or a dead job resumes too; audited |

- **Webhook:** a signed body over the item limits → **413** `payload_invalid`, nothing stored. The unmapped quarantine reason is `webhook_unmapped`.
- **Error taxonomy:** `app/whatsapp/contracts.py` `ERROR_TAXONOMY` / `ProviderError` maps every Batch 08 §4 error class to a safe HTTP status and a retry class (`never`, `after_backoff`, `manual_investigation`). `provider_uncertain` is never retried blindly.
- **P5.3:** test sends record `simulated_transport`. Readiness counts only real-network sends as WATEST-10 evidence.
- **P5.5 pilot:**
  - after the reservation it re-reads the pilot status (pause or revoke) and the connection, as well as the stop and the live gate;
  - `provider_auth` or `provider_quota` automatically pauses the pilot (`pause_reason: provider_error`) until an owner resumes it.
- **P4.3 contacts:** creating a contact whose number is an active WhatsApp test recipient → 409.

## P6.2 reply proposals ([ADR-032](../adr/ADR-032-grounded-reply-proposals.md))

All routes are under `/api/v1/inbox/whatsapp/messages/{message_id}`, for owners and operators (CSRF on writes); observers get 403. Every response carries `private, no-store`.

| Route | Result |
|---|---|
| `POST …/reply-proposals` `{offer_id?, conversation_id?}` | 201 a new version, or 200 the same proposal for unchanged inputs. 409 if the mode is off, the message is not on the org's enabled connection, or the `conversation_id` does not match. 422 for any other field (recipient, tool, ...) |
| `GET …/reply-proposals` | `{items: [{id, version, stale, superseded, rejected, sent: false, label: "DRAFT — NOT SENT", proposal: reply.v1}], mode}` |
| `POST …/reply-proposals/{proposal_id}/reject` `{reason}` | 201 once, then 409 |

**`reply.v1`:**
- `status`, `proposed_reply|null`, `language_fallback`, `inbound_language`, `intent`, `intent_observation_id`, `safety_flags`;
- `confirmed_facts[{code, text, message_id, start, end, attribution: "prospect_stated", verified: false}]`, `open_questions`, `missing_claims`;
- `recommended_action` (allowlist), `escalate`, `citations[{kind, key, digest, sentence}]`;
- `snapshot{offer_id, offer_revision, content_sha256, claims_digest, locale: "en"}`, `abstention_codes`;
- `composer_version`, `policy_version`, `model_version: null`, `prompt_version: null`, `tool_calls: 0`, `generated_at`.

The inbox timeline carries `reply_proposals` on each inbound entry, and `reply_mode` (`off`, `fixtures` or `inbound`).

## P6.3 conversation ownership ([ADR-033](../adr/ADR-033-conversation-ownership-and-dispatch-fence.md))

Routes are under `/api/v1/inbox/whatsapp`. Every response carries `private, no-store`, and nothing here can send.

| Route | Who | Result |
|---|---|---|
| `GET /threads/{thread_id}/ownership` | all roles | `{state, owner_type, owner, owner_user_id, owner_generation, revision, auto_replies: "disabled" | "simulation_only", handoff, history[], attempts[{state, deny_reason, queued_generation, submitted_before_takeover, submitted_before_disable}], policy_version}`. `auto_replies` is `"disabled"` unless P6.5 is in simulation with a usable control (ADR-035) |
| `POST /threads/{thread_id}/ownership` `{command, expected_revision, reason, idempotency_key, note?, assignee_id?, urgency?}` | owner and operator (block and reopen: owner only) | 200 `view + {applied}`. 409 for a stale revision, a reused key with a changed request, an invalid transition, or a second active handoff. 422 for an invalid assignee or any extra field. 403 for observers, missing CSRF, or non-interactive actors |
| `GET /handoffs` | all roles | the active tasks, urgent first, then oldest. Masked: no message text |
| `GET /assignees` | owner and operator | the active owners and operators |

**Dispatch attempt states:** queued, then one of:
- denied;
- canceled (`owner_changed`);
- submitting, then accepted, rejected or indeterminate.

An indeterminate attempt is never retried. `transport` is always `simulation`.

## P6.5 simulated auto-replies ([ADR-035](../adr/ADR-035-simulated-auto-replies.md), proposed)

Simulation only: nothing is sent to WhatsApp. `HERMECIOUS_AUTO_REPLIES` is `off` by default; `simulation` is refused at startup in production, with a provider WhatsApp mode, or unless `HERMECIOUS_REPLY_PROPOSALS=fixtures`. There is no control row by default, so nothing is eligible. Routes are under `/api/v1/inbox/whatsapp`, `private, no-store`.

| Route | Who | Result |
|---|---|---|
| `POST /messages/{message_id}/reply-proposals/{proposal_id}/approve` `{content_digest, expected_owner_generation, reason, idempotency_key}` | owner and operator (interactive; four-eyes: not the draft's requester) | 201 new or 200 replay: `{approval_id, kind, seq, expires_at, status: {state, codes}, simulation_only: true}`. 409 with a code (`auto_replies_off`, `conversation_not_agent_owned`, `owner_generation_changed`, `content_changed`, `draft_already_attempted`, `inbound_already_attempted` (another draft of the same message was already attempted: one attempt per inbound message), `already_approved` (a valid approval whose job is still pending or running; once that job has ended without an attempt, a new approval is accepted), `reply_not_current`, `not_low_risk:<code>`, `control_disabled`, …). 403 for observers, missing CSRF, non-interactive actors or `four_eyes_required`. 404 for another organization or a message/proposal mismatch. 422 for any extra field |
| `GET /auto-replies` | all roles | `{flag: "off" \| "simulation", state: "disabled" \| "simulation_only", codes[], control \| null, history[], current_versions: {classifier, composer, policy}, notice, simulation_only: true}` |
| `POST /auto-replies` `{command: "enable" \| "disable", threshold?, intents?, max_auto_per_thread_24h?, max_auto_per_org_24h?, expires_in_days?, expected_seq, reason, idempotency_key}` | enable: owner only; disable: owner and operator | 200 `view + {applied, canceled_attempts}` (`applied: false` for a replay). Defaults: `threshold: "human_each"`, caps 1 and 1, 7 days (at most 30). Enable is 409 `auto_replies_off` while the flag is off; 409 `control_changed` for a stale `expected_seq`; 422 for an intent outside the six draftable ones |

- **Reply-proposal views** (thread view and `GET /messages/{id}/reply-proposals`) gain `content_digest` and `approval: {state: "approved" | "not_approved", codes[], kind: "human" | "policy" | null, expires_at, simulation_only: true}`. `sent: false` and `DRAFT — NOT SENT` are unchanged.
- **Fence:** `dispatch-fence-1.3`. `APPROVAL` is the real approval; every failure is still `reply_not_approved`, and approval never replaces eligibility, the kill switch, the live gate or the connection check.
- **Disable:** takes effect without a restart, is linearized against `final_check` by an advisory lock, and cancels queued P6.5 attempts with `auto_reply_disabled`. An attempt that passed the fence before the disable is not recalled; the ownership view marks it `submitted_before_disable`.
- **Job:** `conversation.auto_reply` v1 (see [job-outbox.md](job-outbox.md)). Its outcomes are kept text-free in `auto_reply_outcomes`; machine steps write no `action_audits` rows.
