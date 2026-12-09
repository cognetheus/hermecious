# ADR-026: A typed Meta WhatsApp Cloud API adapter behind explicit, non-elevating modes

- **Status:** Proposed — awaiting owner acceptance
- **Date:** 2026-10-29
- **Source:** `HERMECIOUS_BATCH_08_P5.1-P5.3.md` §0 and §P5.1; blueprint §4 P5.

## Verified external facts (checked 2026-10-29)

- **Graph API versions:** v26.0 was released on 2026-07-29 and has no end date yet. v25.0 is supported until 2028-07-29. Source: <https://developers.facebook.com/docs/graph-api/changelog>.
- **Pinned version:** v26.0 by default; only {v25.0, v26.0} are accepted.
- **Send endpoint:** `POST https://graph.facebook.com/{version}/{phone-number-id}/messages`.
- **Send success shape:** `messages[].id`, where `message_status` is one of `accepted`, `held_for_quality_assessment` or `paused`. Source: Cloud API messages reference.
- **What a success means:** the call was accepted. It is **not** sent, delivered or read.
- **No idempotency key on Graph:** application idempotency is internal only. A timeout after the request was written has an unknown outcome.

## Decision

### 1. Modes are an explicit, fail-closed boundary (`HERMECIOUS_WHATSAPP_MODE`)

| Mode | Allowed | Refused at startup |
|---|---|---|
| `simulation` (default) | The P4.5 fake only | Any Meta ID or credential |
| `contract_test` | An injected local fake HTTP layer | A real access token, or any environment other than `test` |
| `provider_test` | One confirmed Meta *test* WABA and phone | The production environment; a phone listed in `HERMECIOUS_WHATSAPP_PRODUCTION_PHONE_NUMBER_IDS`; a missing `…_TEST_IDENTITY_CONFIRMED_BY`/`_AT` (an operator checklist record, never inferred from names) |
| `production` | Inbound webhooks and read-only templates (P5.2/P5.3) | Any environment other than `production`; a missing app secret or verify token |

- **`HERMECIOUS_LIVE_OUTBOUND_ENABLED=true` refuses to start.** It cannot be enabled before P5.5 and is never silently ignored. *(Amended by ADR-030: see "Amendments" below.)*
- **`HERMECIOUS_WHATSAPP_TEST_OUTBOUND_ENABLED`** (P5.3) is valid only in `contract_test` (which reaches only an injected local fake) and `provider_test`, as ADR-028 records and `app/whatsapp/config.py` enforces.
- **`build_transport` is the only constructor, and it never elevates a mode:**
  - `simulation` → `LiveTransportForbidden`;
  - `production` → `LiveTransportForbidden` (until P5.5; amended by ADR-030, see below);
  - `contract_test` → requires an injected fake;
  - `provider_test` → the bound connection must equal the configured WABA, phone and version exactly.

### 2. One organization per connection (migration 0020, `provider_connections`)

- **Uniqueness:** one connection per organization, and a phone-number ID belongs to exactly one organization.
- **IDs:** digits only, checked in the DB and in `ProviderConnectionView`, because they become URL path segments.
- **Credentials:** `credential_ref` names the secret source (`env:…`); the secret stays in the environment.
- **Binding:** `bind_connection` (owner only) binds the *configured* IDs; nothing comes from a request.
- **No fallthrough:** `connection_for` refuses when the stored binding differs from the configured credentials.

### 3. Transport (`app/whatsapp/transport.py`)

- **Template messages only.** `SendIntent` carries a `recipient_ref`, never a phone number or URL (`extra="forbid"`). The number comes only from a server-side `ResolvedRecipient` (the P5.3 registry).
- **Template parameters are plain text:** no links, numbers or control characters; at most 5 components, 10 parameters each, 200 characters per parameter.
- **Refused before any network call:**
  - not `APPROVED` (the provider's own string);
  - the provider category does not fit the purpose (`operator_test` → MARKETING or UTILITY; AUTHENTICATION and unknown categories fail closed);
  - a different WABA, a name or language mismatch, wrong placeholder counts;
  - a disabled connection, a cross-organization intent, a recipient mismatch, or `service_text`.
- **Outcomes:**
  - `accepted`: a valid `wamid`.
  - `definitive_rejected`: typed `provider_auth`, `provider_quota`, `provider_transient` or `provider_bad_request`, with a retry class. Only the numeric code is kept; the provider's message text never is.
  - `indeterminate`: a reset or timeout after the write, or a malformed or oversized 2xx. Never resent.
- **Egress:** the existing `PinnedHttpsClient` (ADR-013) gains `request_json`. It sends a Bearer header and JSON, returns the status for typed mapping, raises `UpstreamUncertain` once bytes may have been written, and is limited to three exact Graph paths per connection: messages, message_templates, and the phone-number resource for the health check. Its 15 s timeout is one total deadline for the whole request, not a per-recv timeout; passing it after the write is also `UpstreamUncertain` (fact recorded 2026-12-09, audit G07).
- **No second HTTP client** and no new runtime dependency.
- **No dispatch in P5.1.** No route, job type or campaign path imports the transport. P5.3 adds exactly one guarded operator test caller.

## Consequences

- Contract tests run fully offline.
- The P4.5 simulator remains fake-only; its package never imports `app.whatsapp`.
- Production outbound cannot be configured at all. *(True until P5.5; amended by ADR-030, see below.)*

## Amendments

### Superseded by later ADRs (factual record of the current code, 2026-12-09)

- **ADR-028 (P5.3):** `POST /api/v1/integrations/whatsapp/test-sends/{id}/confirm` sends one owner-confirmed test template in `contract_test` or `provider_test`.
- **ADR-030 (P5.5):** in `production` mode, `build_transport` returns a read-only catalog client (`purpose="production_read"`), and a sending client (`purpose="production_send"`) only when the deploy-time live gate is open. `HERMECIOUS_LIVE_OUTBOUND_ENABLED=true` starts only with the production environment, `HERMECIOUS_WHATSAPP_MODE=production`, a build SHA, and a named approver with a timezone-aware, non-future approval time. `POST /api/v1/release/whatsapp/pilot-sends/{id}/confirm` sends under an active pilot authorization.

### Amendment (proposed, awaiting owner): audit G13 fixes, 2026-12-09

These make the adapter stricter. None of them opens a send path.

1. **Gateway 5xx is `indeterminate`.** A 502 or 504 (any body), or another 5xx without a readable Graph `error.code`, is `indeterminate` / `provider_uncertain` and not retriable: a gateway can answer after forwarding the request, so Meta may have sent the message (Batch 08 §4 and §P5.1.2). Only a 5xx carrying a Graph error code stays `definitive_rejected` / `provider_transient`. Read-only calls (catalog, health check) still report an unreadable 5xx as `provider_transient`, because they have no side effect.
2. **Named placeholders are unsupported.** A template is `supported` only when every BODY and HEADER `{{…}}` is positional and any reported `parameter_format` is `POSITIONAL`. The contract has no named parameter, so a `{{first_name}}` template can never be filled and is never usable.
3. **The `provider_test` attestation must be unambiguous.** `…_TEST_IDENTITY_CONFIRMED_BY` must have at least 2 non-blank characters, and `…_TEST_IDENTITY_CONFIRMED_AT` must be timezone-aware and not in the future, matching the other human attestations (OSM review, live-outbound approval, intent gate).
4. **Binding conflicts are typed.** `bind_connection` refuses with 409 when the organization is already bound to a different phone-number ID (it is never silently re-pointed), and maps a concurrent bind's unique-constraint violation to 409 instead of a 500. **Open owner decision:** whether an audited re-bind to a new number should exist; until then the safe default is the 409.
5. **Health check.** An egress-policy refusal is `policy_denied` (it was `provider_transient`), the same as the catalog read.
6. **Inbound DTOs.** `DeliveryUpdate` and `IncomingMessage` are bounded (printable provider ids of at most 256 characters, digit-only phone ids, a 64-hex keyed sender digest, a sha256 dedupe key, a code of at most 16 digits). They are not emitted: the P5.2 inbox stores the normalizer's `webhook.Item` (ADR-027).

## Rollback

- Set `HERMECIOUS_WHATSAPP_MODE=simulation` and clear the credentials.
- The `provider_connections` rows are inert identifiers; disable a row with `enabled=false`. Never delete history.
