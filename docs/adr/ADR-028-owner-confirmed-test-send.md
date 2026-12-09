# ADR-028: One owner-confirmed real test template, to one allowlisted operator-owned number

- **Status:** Proposed — awaiting owner acceptance
- **Date:** 2026-10-30
- **Source:** `HERMECIOUS_BATCH_08_P5.1-P5.3.md` §P5.3, §2 and §4.

## Context

Batch 08 lets the system send exactly one kind of real message: a Meta-approved template sent to a test number the owner controls, so the P5.1 transport and the P5.2 status path can be proven end to end. Prospect outreach stays off: `HERMECIOUS_LIVE_OUTBOUND_ENABLED=true` refuses to start, and P5.5 owns the go/no-go decision.

## Decision

### 1. One sender, reachable from one route

- `app/whatsapp/test_sends.py` is the only module that imports the transport and the only caller of `send_template`. The WAAD-10 unit test enforces both, and pins the exact list of WhatsApp POST routes.
- No job type, campaign, draft, account, contact or simulator path reaches it.
- There is no route that takes a phone number, body, campaign, account or URL. Request bodies use `extra=forbid`.

### 2. Modes and switches (all must hold at confirm time)

- `HERMECIOUS_WHATSAPP_MODE` is `provider_test`, or `contract_test` for automated tests, where a fake Graph layer is injected and no socket opens.
  - `simulation` and `production` refuse with 409.
- `HERMECIOUS_WHATSAPP_TEST_OUTBOUND_ENABLED=true` is a separate test kill switch. It is never a production override and is refused in any other mode.
- The organization's connection is bound and matches the configured WABA, phone and mode. Its version is unchanged since the preview.

### 3. Recipients come from a server-side allowlist

- `HERMECIOUS_WHATSAPP_TEST_RECIPIENTS` lists at most 5 E.164 numbers. It is a `SecretStr` because it is personal data, and is kept in the untracked `.env`.
- An owner registers a number only if all of these hold:
  - it is on that list;
  - it is not a sourced contact in any key generation;
  - it is not suppressed.
- Registration stores a 20–500 character consent statement.
- Only a keyed digest and a mask (`+92 ••••••• 201`) are stored. At confirm time the number is recovered by matching the digest against the allowlist, so it is never read from a request or the lead database.
- Revoked recipients are never reactivated automatically.

### 4. Provider-authoritative catalog

- An owner sync reads `GET /{WABA}/message_templates`. It is paginated and stops after 10 pages.
- Meta's strings (status, category) are stored exactly. A template missing from a sync becomes `NOT_RETURNED`; nothing is kept as approved by default.
- A template is usable for a test only if it is:
  - fresh (fetched within 15 minutes);
  - `APPROVED`;
  - `UTILITY` or `MARKETING`;
  - free of header parameters and unsupported components.
- `AUTHENTICATION`, `PAUSED`, `PENDING`, stale templates and media headers are refused.
- No template is assumed to exist. The fixture name `hermecious_test_ping` is synthetic.

### 5. Two steps: preview, then owner confirmation

The spec's states `created → preflight_passed → awaiting_confirmation` are collapsed into one transaction: a preview that fails preflight is never stored.

1. **`POST /test-sends`** (owner or operator, CSRF) creates a non-sending preview and returns it once:
   - an exact preview digest covering the phone and WABA IDs, the template id, name, language, category and components digest, the parameters and the recipient;
   - a 10-minute expiry;
   - a one-time confirmation nonce. Only its SHA-256 is stored.

   The same idempotency key with the same payload returns the same record without a nonce. A changed payload returns 409.
2. **`POST /test-sends/{id}/confirm`** (owner only, CSRF) runs in this order:
   1. locks the row and checks the digest and nonce in constant time;
   2. re-checks mode, kill switch, binding, recipient (active, allowlisted, not suppressed, not a sourced contact) and the daily cap (3 attempts per Asia/Karachi day);
   3. re-fetches the template from Meta by name: it must still be `APPROVED` with the same components digest;
   4. **reserves** the row and commits;
   5. makes **exactly one** Graph call;
   6. records `provider_accepted`, `definitively_rejected` or `indeterminate`.

   - Any failed re-check ends the preview as `denied` with a reason, makes zero Graph calls, and requires a new preview.
   - A partial unique index allows only one `reserved` row per connection.
   - A replayed confirmation, including one that lost a race, returns the recorded outcome and never sends again.
3. The session is not re-authenticated: the repository has no step-up auth. The owner role, CSRF and the one-time nonce are the controls.

### 6. Outcomes are honest

- **Acceptance is not delivery.**
  - `provider_accepted` stores the `wamid` and shows `accepted_unknown_delivery`.
  - `sent`, `delivered` and `read` come only from signed P5.2 webhooks, joined by `(connection, wamid)` when the record is read. A status that arrived before the confirm returned is therefore reconciled too.
- **No outcome triggers a resend**, whether a timeout, a malformed 2xx or an oversized response (`indeterminate`/`provider_uncertain`), a 429 (`provider_quota`) or a 401 (`provider_auth`).
- **Stale reservations:** a reservation older than 2 minutes, for example after a worker crash, can only be marked `indeterminate` by an owner.
- **Audit:** every preview, confirmation, registration, revocation, sync and manual mark is audited.

### 7. UI

`/integrations/whatsapp` shows:

- the connection status;
- the catalog with freshness;
- masked recipients;
- the preview form;
- a confirmation dialog titled **"This will send a REAL WhatsApp message to my registered test number."**, which needs a checkbox before the owner-only send button is enabled;
- a timeline of webhook statuses.

Observers see redacted status only and no controls. There is no "send to account", campaign, bulk or free-form recipient control.

## Consequences

- **Evidence:** WATEST-01..09 are verified offline, against Postgres and a fake Graph layer. **WATEST-10 (a real receipt) is BLOCKED_EXTERNAL** until the owner supplies Meta test credentials, a Meta test phone number and a verified test recipient, and performs the confirmation. It is never marked verified from mocks.
- **Rollback:** set `HERMECIOUS_WHATSAPP_TEST_OUTBOUND_ENABLED=false`, which denies confirms immediately, or switch the mode back to `simulation`. Migration 0022 is additive and downgrades cleanly.

## Amendment (2026-11-03, audit)

- **Evidence flag:** each test send records `simulated_transport` (true unless the pinned real Graph client made the call; existing rows default to true). The P5.5 readiness check counts only real sends as WATEST-10 evidence, so a contract-test fake plus a synthetic webhook can never pass.
- **Collisions:** a contact can no longer be created on an active test recipient's number (P5.4: a test phone is never a prospect). A contact that already exists, for example from an import, is still denied at confirmation (`recipient_is_sourced_contact`).
- **Reservation:** the in-flight uniqueness check and the P5.4 thread update commit together, so a concurrent confirmation returns 409 rather than 500.

## Amendment (2026-12-09, audit group G14): factual corrections to match the code

This amendment does not change the status line above.

- **§1, importers.** Since P5.5 and ADR-030, `test_sends.py` is no longer the only module that imports the transport. `app/release/pilot.py` is the second sender (the gated production pilot), and `app/release/service.py` reads the production catalog read-only. The WAAD-10 unit test pins exactly these importers and senders.
- **§5 step 2, confirm order.** The template is now re-fetched from Meta first. Then the connection row, the test-recipient row and the P5.4 thread row are locked. The recipient checks (active, allowlisted, not suppressed, not a sourced contact) and the daily cap are read again in the transaction that commits the reservation. So a STOP or a revocation committed during the Meta round-trip is seen, and two confirmations cannot both pass the cap. The STOP writer touches the same thread row before it inserts the suppression, so the two run one after the other. A denial found after the thread was touched leaves no thread behind.
- **§5 step 2.3, template identity.** The Meta template id and the category must also still match the preview. A recategorized template (for example UTILITY to MARKETING), or a different template with the same name, is denied with `template_changed`.
- **§4, rate limit.** A sync is refused with 429 and `Retry-After` if this connection's catalog was fetched in the last 60 seconds. This is the "rate-limited" requirement of P5.3.2.
- **§6, audit.** Denied and expired confirmations and cancellations are now audited as `whatsapp.test_send_denied`, `whatsapp.test_send_expired` and `whatsapp.test_send_cancelled`. Each entry has the request id, the reason, the template and the masked recipient only.
- **§6, diagnostics.** The full view of a test send returns:
  - its audit entries (action, time, request id);
  - the time of the confirm-time template check;
  - the time of the accepted call.

  The wording is shown from the catalog only while the catalog row still has the previewed components digest. Otherwise it is withheld and flagged `catalog_changed_since_preview`.
- **§7, UI.**
  - An `indeterminate` attempt reads "unknown: possibly sent". A `reserved` one reads "in flight: outcome unknown". Neither reads "not sent".
  - The connection status reports the deployment's `HERMECIOUS_LIVE_OUTBOUND_ENABLED` value instead of a constant.

## Amendment (proposed, awaiting owner): reconciling `indeterminate` test sends

Spec P5.3.3 says: "Reconcile status if webhook proves ID; otherwise operator manually investigates before any new explicit attempt." The code does not do this today:

- `indeterminate` is terminal, and there is no resolve action.
- The 0022 CHECK ties `provider_accepted` to a non-null `wamid`, so a wamid seen later cannot be attached.
- A new preview and confirm are not blocked while an `indeterminate` row exists. Only runbook §2 step 5 asks the owner to check first.

**Proposed safe default:**

1. Add an owner-only, audited resolve action with two outcomes:
   - `observed_sent`: link a wamid from an unmatched signed status for the same connection;
   - `not_received`.
2. Then refuse new confirms on the connection while an unresolved `indeterminate` row exists.

Until the owner decides, this is a known deviation. The UI now labels such rows "possibly sent; check the test phone and the Meta dashboard before any new preview".
