import Link from "next/link";
import { notFound } from "next/navigation";

import { karachiTime } from "../../../lib/accounts";
import { apiGet, type CurrentUser } from "../../../lib/api";
import type { EvalRun } from "../../../lib/evaluation";
import NewEvaluation from "../new-evaluation";
import { FinalizeRun, ItemReview } from "./actions";
import { ClaimSummary } from "./claim";

export const dynamic = "force-dynamic";

export default async function EvaluationPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const [{ body: me }, response] = await Promise.all([
    apiGet<CurrentUser>("/api/v1/auth/me"),
    apiGet<EvalRun>(`/api/v1/evidence-evals/${encodeURIComponent(id)}`),
  ]);
  if (response.status === 404 || response.status === 422) notFound();
  const run = response.body;
  const canEdit = me.role !== "observer";
  return (
    <main>
      <p>
        <Link href="/quality">All evaluations</Link>
      </p>
      <h1>Evidence evaluation ({run.kind.replace("_", " ")})</h1>
      <p role="status">
        State: <strong>{run.state}</strong>
        {run.result_reason ? ` — ${run.result_reason}` : ""}
      </p>
      <p>
        Corpus {run.corpus_status}: {run.accounts} accounts ({run.real_accounts} real, {run.synthetic_accounts} synthetic,{" "}
        {run.accounts_without_claims} with no displayed facts); seed {run.seed}; fingerprint <code>{run.corpus_fingerprint.slice(0, 16)}</code>
      </p>
      <p>
        {run.denominator !== null
          ? `Supported ${run.numerator}/${run.denominator}; failed claims still displayed: ${run.still_displayed_failures}`
          : `${run.items - run.pending} of ${run.items} claims reviewed`}
        ; created {karachiTime(run.created_at)}
        {run.baseline_run_id ? (
          <>
            {" "}
            (baseline <Link href={`/quality/${run.baseline_run_id}`}>run</Link>)
          </>
        ) : null}
      </p>
      {canEdit && !run.finalized_at ? <FinalizeRun runId={run.id} version={run.version} /> : null}
      {canEdit && run.finalized_at && run.kind === "baseline" ? <NewEvaluation baselineRunId={run.id} /> : null}
      <h2>Displayed factual claims ({run.items})</h2>
      {(run.item_list ?? []).map((item) => (
        <article key={item.id} aria-label={`Claim ${item.display_text.slice(0, 60)}`}>
          <ClaimSummary item={item} />
          {canEdit ? <ItemReview runId={run.id} item={item} finalized={Boolean(run.finalized_at)} /> : null}
        </article>
      ))}
      <h2>Sampled accounts ({run.sampled_accounts?.length ?? run.accounts})</h2>
      <p>
        Every account in the frozen sample, including those that display no claim. Confirm each school exists;
        provenance is as of now.
      </p>
      <table>
        <caption>Sampled accounts</caption>
        <thead>
          <tr>
            <th scope="col">School</th>
            <th scope="col">Locality</th>
            <th scope="col">Provenance now</th>
            <th scope="col">Displayed claims</th>
          </tr>
        </thead>
        <tbody>
          {(run.sampled_accounts ?? []).map((account) => (
            <tr key={account.account_id}>
              <td>
                <Link href={`/accounts/${account.account_id}`}>{account.canonical_name ?? account.account_id}</Link>
              </td>
              <td>{account.locality ?? "unknown"}</td>
              <td>{account.provenance_now ?? "unknown"}</td>
              <td>{account.claims}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </main>
  );
}
