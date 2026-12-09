# Secrets rules

These rules apply to every contributor, human or agent, and to every subphase. `scripts/verify-setup.sh` enforces the mechanically checkable ones.

## Rules

1. **Never commit a secret.** `.env` and any `.env.*` file except `.env.example` are git-ignored. Do not force-add them.
2. **`.env.example` holds names, not values.** Secret variables have an empty value. Their names contain `PASSWORD`, `SECRET`, `TOKEN`, `PRIVATE_KEY`, `API_KEY` or `ENCRYPTION_KEY`. Personal-data variables follow the same rule: their names contain `RECIPIENTS` (for example `HERMECIOUS_WHATSAPP_TEST_RECIPIENTS`, ADR-028), and their values live only in the untracked `.env`. A URL value may not embed credentials (`scheme://user:password@host`). Pass credentials in their own secret variable instead. A commented-out assignment (`# KEY=value`) is still committed text and gets the same checks. Non-secret defaults, such as the log level, may have values.
3. **Empty means fail closed.** A missing or empty secret never falls back to a built-in default. Config validation (P0.4, `app/core/settings.py`) enforces this in one of three ways:
   - **Refuse to start.** Production refuses to start without a secret it requires (for example `HERMECIOUS_CONTACT_HMAC_SECRETS`), and a WhatsApp mode refuses to start without the Meta credentials it needs (`app/whatsapp/config.py`).
   - **Refuse the operation.** Outside production the API starts without `HERMECIOUS_CONTACT_HMAC_SECRETS`, and the contact endpoints answer 503 until it is set (ADR-022; kept by the owner decisions of 2026-10-25 recorded in `EXECUTION_LEDGER.md`).
   - **Keep nothing.** With `HERMECIOUS_INBOUND_CONTENT_SECRETS` unset, no inbound message text is retained at all, in any environment (ADR-029).
4. **Local `.env` is owner-only.** Run `chmod 600 .env`. Verification fails if the file is readable by the group or by others.
5. **Add variables when they are first used.** The P0.1 baseline declared the environment name and the business timezone. The timezone variable was later removed because no code read it: the blueprint fixes the business timezone at `Asia/Karachi`, and `app/core/clock.py` hard-codes it as `BUSINESS_TZ`. Any later variable is added to `.env.example` only by the subphase whose code first reads it, and is documented in the same change.
6. **Secrets never reach logs, model prompts, model-run records, audit digests, fixtures or error messages.** Secret masking and its gate (“no secrets in logs”) landed in P0.4 (`docs/runbooks/observability.md`).
7. **Use unique values per environment.** Do not reuse development secrets in production. Generate them with a CSPRNG, for example `openssl rand -base64 48`.
8. **Production secrets stay off the repository and off developer laptops.** They are provisioned only on the VPS (P11.3).

## If a secret is committed or leaked

1. Rotate the secret at its provider immediately. Treat it as compromised even if the commit was never pushed.
2. Remove it from the working tree and add the ignore rule if one was missing.
3. Rewriting published git history requires the owner's explicit approval. Rotation is the actual fix and comes first.
4. Record the incident and the rotation in `EXECUTION_LEDGER.md`, without the secret value.
