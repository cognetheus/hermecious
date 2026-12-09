import Link from "next/link";
import { notFound } from "next/navigation";

import { karachiTime } from "../../../../lib/accounts";
import { apiGet, type CurrentUser } from "../../../../lib/api";
import { ACTIVE, isActive, type Run, type RunCandidate, statusLabel } from "../../../../lib/discovery";
import { Candidate } from "./candidate";
import { CancelRun, RunRefresher } from "./run-actions";

export const dynamic = "force-dynamic";

export default async function RunPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const path = `/api/v1/discovery/runs/${encodeURIComponent(id)}`;
  const [{ body: me }, response, candidates] = await Promise.all([
    apiGet<CurrentUser>("/api/v1/auth/me"),
    apiGet<Run>(path),
    apiGet<{ items: RunCandidate[] }>(`${path}/candidates`),
  ]);
  if (response.status === 404 || response.status === 422) {
    notFound();
  }
  const run = response.body;
  const canEdit = me.role !== "observer";
  const items = candidates.status === 200 ? candidates.body.items : [];
  const active = isActive(run); // polling stops when the worker is gone
  const open = ACTIVE.includes(run.status); // a lost run can still be closed with cancel
  return (
    <main>
      <p>
        <Link href="/discovery">All discovery runs</Link>
      </p>
      <h1>Discovery run</h1>
      {run.synthetic ? <p>Synthetic fixture data: fictional records, not real Lahore schools.</p> : null}
      <p role="status" aria-live="polite">
        Status: {statusLabel(run)}
        {run.cancel_requested && open ? " (cancellation requested)" : ""}
      </p>
      {active ? <RunRefresher /> : null}
      <dl>
        <dt>Source and area</dt>
        <dd>
          {run.provider}; {run.area_label}; rights {run.rights_policy_version}
        </dd>
        <dt>Counts</dt>
        <dd>
          examined {run.examined_count}; staged {run.staged_count}; rejected by rules {run.rejected_count}; shown{" "}
          {run.displayed_count} (maximum {run.budget.max_candidates})
        </dd>
        <dt>Review</dt>
        <dd>
          {run.review_counts.accepted} accepted; {run.review_counts.rejected} rejected; {run.review_counts.deferred}{" "}
          deferred; {run.review_counts.pending} pending
        </dd>
        <dt>Times (Asia/Karachi)</dt>
        <dd>
          created {karachiTime(run.created_at)}; started {karachiTime(run.started_at)}; finished{" "}
          {karachiTime(run.finished_at)}
        </dd>
      </dl>
      <p>This run is bounded and is not a complete list of schools in {run.city}.</p>
      {run.attribution ? <p>{run.attribution}</p> : null}
      {canEdit && open ? <CancelRun runId={run.id} /> : null}
      <h2>Listings ({items.length})</h2>
      {items.length === 0 ? (
        <p>{active ? "Waiting for the worker…" : "No listings were found by this bounded run."}</p>
      ) : (
        items.map((item) => <Candidate key={item.candidate_id} item={item} runId={run.id} canEdit={canEdit} />)
      )}
    </main>
  );
}
