"""Evidence evaluation runs and frozen items are immutable in the database (P3.4 audit finding F112).

Before this, only verdicts and remediations were append-only; a direct UPDATE could rewrite a finalized run's
result (which opens the downstream enrollment gate) or a frozen item's text and citations. Now:
- `evidence_eval_runs`: never deleted. The frozen sample (kind, baseline, seed, method, accounts, exclusions,
  fingerprint, corpus counts, creator) never changes; once `finalized_at` is set, nothing changes.
- `evidence_eval_items`: never deleted. Only `verdict` and `version` change, and only while the run is open.
TRUNCATE (disposable test databases only) is not a row operation and is unaffected.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-09
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RUN_GUARD = """
CREATE FUNCTION hermecious_eval_run_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'evidence_eval_runs are immutable audit records' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.finalized_at IS NOT NULL THEN
        RAISE EXCEPTION 'evidence_eval_runs: a finalized run is immutable' USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.id, NEW.organization_id, NEW.kind, NEW.baseline_run_id, NEW.idempotency_key, NEW.selection_method,
        NEW.seed, NEW.account_ids, NEW.excluded_accounts, NEW.corpus_fingerprint, NEW.corpus_status,
        NEW.real_accounts, NEW.synthetic_accounts, NEW.created_by, NEW.created_at)
       IS DISTINCT FROM
       (OLD.id, OLD.organization_id, OLD.kind, OLD.baseline_run_id, OLD.idempotency_key, OLD.selection_method,
        OLD.seed, OLD.account_ids, OLD.excluded_accounts, OLD.corpus_fingerprint, OLD.corpus_status,
        OLD.real_accounts, OLD.synthetic_accounts, OLD.created_by, OLD.created_at) THEN
        RAISE EXCEPTION 'evidence_eval_runs: the frozen sample is immutable' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""

ITEM_GUARD = """
CREATE FUNCTION hermecious_eval_item_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'evidence_eval_items are immutable audit records' USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM evidence_eval_runs r
               WHERE r.organization_id = OLD.organization_id AND r.id = OLD.run_id AND r.finalized_at IS NOT NULL) THEN
        RAISE EXCEPTION 'evidence_eval_items: items of a finalized run are immutable' USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.id, NEW.organization_id, NEW.run_id, NEW.account_id, NEW.item_kind, NEW.ref, NEW.display_text,
        NEW.fact_ids, NEW.citations, NEW.real_provenance, NEW.eligibility_at_freeze)
       IS DISTINCT FROM
       (OLD.id, OLD.organization_id, OLD.run_id, OLD.account_id, OLD.item_kind, OLD.ref, OLD.display_text,
        OLD.fact_ids, OLD.citations, OLD.real_provenance, OLD.eligibility_at_freeze) THEN
        RAISE EXCEPTION 'evidence_eval_items: a frozen claim is immutable' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.execute(RUN_GUARD)
    op.execute(ITEM_GUARD)
    op.execute(
        "CREATE TRIGGER evidence_eval_runs_immutable BEFORE UPDATE OR DELETE ON evidence_eval_runs"
        " FOR EACH ROW EXECUTE FUNCTION hermecious_eval_run_guard()"
    )
    op.execute(
        "CREATE TRIGGER evidence_eval_items_immutable BEFORE UPDATE OR DELETE ON evidence_eval_items"
        " FOR EACH ROW EXECUTE FUNCTION hermecious_eval_item_guard()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER evidence_eval_items_immutable ON evidence_eval_items")
    op.execute("DROP TRIGGER evidence_eval_runs_immutable ON evidence_eval_runs")
    op.execute("DROP FUNCTION hermecious_eval_item_guard()")
    op.execute("DROP FUNCTION hermecious_eval_run_guard()")
