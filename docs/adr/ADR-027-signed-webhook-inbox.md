# ADR-027: The Meta webhook is HMAC-authenticated, durably stored before 2xx, and processed idempotently

- **Status:** Proposed — awaiting owner acceptance
- **Date:** 2026-10-30
- **Source:** `HERMECIOUS_BATCH_08_P5.1-P5.3.md` §P5.2 and §4.

## Decision

### 1. Endpoints

They are public by design, because Meta has no session. They are the only entries in `PUBLIC_API_PATHS` besides login, and the startup guard still fails on any other unprotected route.

- **`GET /api/v1/integrations/whatsapp/webhook`:**
  - requires exactly `hub.mode=subscribe` and a constant-time `hub.verify_token` match;
  - the challenge must match `^[A-Za-z0-9_-]{1,128}$` and is returned as `text/plain`;
  - anything else is a bodyless 403. The token is never echoed.
- **`POST …/webhook`:**
  - unset app secret → 503 (fail closed);
  - not `application/json` → 415;
  - body over **256 KiB** → 413 (Meta batches are small; the cap bounds parse time);
  - `X-Hub-Signature-256` is verified as `sha256=<hex>`, HMAC-SHA256 over the **exact raw bytes** with the app secret, compared in constant time. Missing, malformed or wrong → 401, and **nothing is stored**;
  - storage failure → 503 (Meta retries). 200 only after commit.
- **Logs:** request logs carry the path only. The redactor now also masks any key *ending* in a sensitive word (`hub.verify_token=`, `app_secret:`).

### 2. Binding comes from configuration, never from the payload

- A change is attached only if `metadata.phone_number_id` is the configured phone, `entry.id` is the bound connection's WABA, the connection is enabled, and its mode matches the configured mode.
- Anything else counts as `unmapped`: no tenant data is stored, only a counter on the envelope.
- `organization_id` is never read from the payload.

### 3. Storage (migration 0021)

- **`provider_webhook_envelopes`:** one row per delivery. It holds a body digest and counts, with no tenant data. The raw body is **not** retained.
- **`provider_event_items`:**
  - one per logical fact, unique per connection on `logical_key`:
    - a message: `msg:connection:wamid`;
    - a status: `status:connection:wamid:status:timestamp:error`;
    - other: a canonical digest;
  - a redelivered or overlapping batch inserts only its new items;
  - `arrival_seq` (DB identity) gives processing order;
  - signed but unusable items are stored `quarantined` with a reason: a future timestamp (more than 5 minutes ahead), a stale one (over 8 days), an invalid id, or an unsupported field.
- **`provider_status_observations`** (append-only): every genuine observation.
- **`provider_message_status`:** the projection.
- **`provider_inbound_messages`** (append-only):
  - unique per connection and wamid;
  - the sender as a P4.3 keyed digest plus a masked hint;
  - **no text body** (only kind, length and a STOP flag);
  - `assignment` is `contact` or `unassigned`.
- **`provider_service_windows`:** for a known contact, `max(prior, verified provider timestamp)`.
- **Retention:** no raw bodies or texts are stored. Envelopes, items and observations are audit history; a purge policy is deferred to P5.4 with the inbox UI. *(Never resolved: see "Retention of webhook metadata" below.)*

### 4. Processing (`provider_inbox.process` v1, an allowlisted P1.5 job, enqueued in the receive transaction)

- **Claiming:** one pending item per transaction, claimed `FOR UPDATE SKIP LOCKED`; the domain change and the processed marker commit together.
- **Failures:** a storage error leaves the item pending and the job retries; any other error parks only that item as `failed`; the lease is renewed between items (ADR-025).
- **Projection rules** (`inbox.project`):
  - sent < delivered < read; never downgraded;
  - `failed` after delivered or read → kept, with conflict `failed_after_delivered`;
  - success after `failed` → success, with conflict `success_after_failed`;
  - `unknown` adds no information.
  - Statuses for wamids with no local send are kept as observations and a projection, but no fake message row is created.
- **Inbound:**
  - A known contact (digest match) updates the service window. That is service-reply provenance used by P4.3 `decide()`, **never marketing consent**.
  - An unknown sender stays `unassigned`: no contact, account or consent is created.
  - An authenticated STOP or unsubscribe (English or Urdu) inserts a P4.3 suppression (contact or bare number, `opt_out`), audited with `source: whatsapp_inbound_stop` under the connection owner. Suppressions are never reopened automatically.
- **No replies:** nothing replies, sends, or enqueues a template or campaign.

## Consequences

- **The P4.3 service-reply window can be real.** It is still simulation-only; P5.3 governs the only send.
- **Earlier guards were refined.** Guards that proved "no message tables" now name the two P5.2 inbound tables explicitly (`INBOUND_PROVIDER_TABLES`) rather than matching on the word.

## Rollback

- **Stop receiving:** unsubscribe the callback at Meta (operator action), or unset the app secret (POST → 503, GET → 403).
- **Data:** keep all stored evidence.
- **Schema:** downgrade 0021 only on a disposable database.

## Amendment (2026-11-03, audit)

- **Oversized batches:** a signed batch over the item limits is refused with **413** and nothing is stored. It is never acknowledged and truncated.
- **Transient database errors** (deadlock, lost connection) during processing are retried by the job and never parked.
- **Parked items** are replayed only through the owner's audited `POST …/inbox/requeue`.
- **Reversible stop:** `HERMECIOUS_WHATSAPP_INBOX_PAUSED` pauses processing; receipt continues.
- **Naming:** the unmapped quarantine reason is `webhook_unmapped`, matching the §4 taxonomy.

## Amendment (proposed, awaiting owner): audit G13, 2026-12-09

These describe the current code after the G13 fixes. Each one is stricter or more complete than before; none relaxes a gate.

1. **Projection is a function of the observation set.** Under the projection row's lock, `inbox.project_all` folds *every* stored observation of the wamid in provider-timestamp order, with ties broken by the fixed order `unknown`, `sent`, `delivered`, `read`, `failed`. The rules in §4 still apply step by step, and the conflict reason is the last contradiction met in that order. Arrival order and worker interleaving no longer change the result: a late-arriving `sent` with an earlier timestamp cannot turn a later `failed` into `sent` (Batch 08 §P5.2.2). The conflict flag is recomputed with the status, not kept sticky.
2. **Malformed signed bodies never become a 500.** A timestamp that is not a string or integer, is longer than 20 characters, or is outside the representable range quarantines only its item as `timestamp_invalid`. Deep nesting and over-long integers make the envelope `payload_invalid` (200). A status error code longer than 16 digits is dropped. A non-scalar `field` name is stored as its type name.
3. **A STOP parked for its timestamp still suppresses.** For a signed, bound incoming message with a valid wamid and a keyed sender digest, quarantined only because of its timestamp, `receive` inserts the P4.3 `opt_out` suppression in the same transaction (audited, `source: whatsapp_inbound_stop_quarantined`). Nothing else is applied: no service window, thread or intent, and the item stays `quarantined` as evidence. This is the only domain write in the receive transaction besides the inbox rows and the job.
4. **No stranded backlog.** When a job reaches its 200-item batch and items are still pending, it enqueues a continuation job (`provider_inbox.continue.<connection>.<job>`). `POST …/inbox/requeue` now enqueues a processing job whenever any item is `pending`, not only when it re-pends `failed` items, so a backlog left by a pause (the paused job is consumed) or by a dead job resumes.
5. **Body read timeout.** The POST refuses a body not fully received within 10 s with 408 `payload_invalid` and stores nothing. Concurrent-connection limits and header/body read timeouts at the network edge are delegated to the HTTPS terminator, which the deployment must provide (runbook §1). The application sets no connection limit.

### Retention of webhook metadata (record of current behaviour; open owner decision)

§3 deferred "a purge policy … to P5.4 with the inbox UI". ADR-029 (P5.4) only purges the sealed inbound *text* after 90 days and keeps "the signed fact and its metadata". So today:

- `provider_webhook_envelopes`, `provider_event_items` (including sender digests and masked hints), `provider_status_observations`, `provider_message_status` and `provider_inbound_messages` have **no TTL and no expiry column**;
- statuses for wamids with no local send are kept indefinitely and reconciled only by the `(connection, wamid)` join when a send with that id exists. There is no bounded-TTL parking as Batch 08 §P5.2.2 describes.

**Open owner decision:** the retention period for this metadata, and whether unmatched statuses expire. Until the owner decides, nothing is purged (keeping evidence is the safe default). No purge is implemented without that approval.
