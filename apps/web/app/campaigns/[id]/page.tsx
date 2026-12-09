import Link from "next/link";
import { notFound } from "next/navigation";

import { karachiTime } from "../../../lib/accounts";
import { apiGet, type CurrentUser } from "../../../lib/api";
import { auditSummary, type CampaignView, NO_CONTACT, PAGE_SIZE, type Preview } from "../../../lib/campaigns";
import { SCENARIOS, SIMULATION_LABEL, type SimulationRun } from "../../../lib/simulations";
import { CandidateActions, DryRun, EditCampaign, Lifecycle } from "./actions";

export const dynamic = "force-dynamic";

export default async function CampaignPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ cursor?: string; digest?: string }>;
}) {
  const { id } = await params;
  const query = await searchParams;
  const path = `/api/v1/campaigns/${encodeURIComponent(id)}`;
  const [{ body: me }, response] = await Promise.all([apiGet<CurrentUser>("/api/v1/auth/me"), apiGet<CampaignView>(path)]);
  if (response.status === 404 || response.status === 422) notFound();
  const campaign = response.body;
  // Later pages carry the first page's digest: if the candidate list changed meanwhile, the API refuses (409) and
  // the page asks for a reload from the start instead of showing a shifted page.
  const cursor = /^\d{1,3}$/.test(query.cursor ?? "") ? Number(query.cursor) : 0;
  const digest = /^[0-9a-f]{64}$/.test(query.digest ?? "") ? query.digest : undefined;
  const page = await apiGet<Preview>(`${path}/preview?limit=${PAGE_SIZE}&cursor=${cursor}${digest ? `&digest=${digest}` : ""}`);
  const changed = page.status === 409;
  const preview = changed ? (await apiGet<Preview>(`${path}/preview?limit=${PAGE_SIZE}`)).body : page.body;
  const shownFrom = changed ? 0 : cursor;
  const runs = (await apiGet<{ items: SimulationRun[] }>(`${path}/simulations`)).body.items;
  const canEdit = me.role !== "observer";
  const open = campaign.status === "draft" || campaign.status === "active";
  return (
    <main>
      <p>
        <Link href="/campaigns">All campaigns</Link>
      </p>
      <h1>{campaign.name}</h1>
      <p role="note">
        <strong>{NO_CONTACT}</strong>
      </p>
      <p role="status">
        Status: {campaign.status}
        {campaign.mode === "fixture" ? " (test-only fixture campaign: synthetic data, never active)" : ""}; revision {campaign.revision};
        offer capabilities {campaign.capability_version}
        {campaign.offer_current ? "" : " (offer no longer published: approvals blocked)"}
      </p>
      {campaign.district ? <p>District label: {campaign.district} (a label only; targeting uses localities)</p> : null}
      {campaign.approval_blocked_reason ? <p>Approvals blocked: {campaign.approval_blocked_reason}</p> : null}
      {canEdit ? <Lifecycle campaignId={campaign.id} status={campaign.status} mode={campaign.mode} /> : null}
      {canEdit && campaign.status !== "cancelled" ? (
        <details>
          <summary>Edit targeting, budgets or offer revision</summary>
          <EditCampaign campaignId={campaign.id} revision={campaign.revision} rules={campaign.rules} budgets={campaign.budgets} />
        </details>
      ) : null}
      <h2>Candidate preview</h2>
      <p>
        {preview.qualifying} qualifying of {preview.total} school accounts (decisions: {campaign.rules.decisions.join(", ")}). Approval
        means a reviewer may prepare a draft later; it is not permission to contact.
      </p>
      <table>
        <caption>Candidates</caption>
        <thead>
          <tr>
            <th scope="col">School</th>
            <th scope="col">Decision and dimensions</th>
            <th scope="col">Why</th>
            <th scope="col">Action</th>
          </tr>
        </thead>
        <tbody>
          {preview.items.map((item) => (
            <tr key={item.account_id}>
              <td>
                <Link href={`/accounts/${item.account_id}`}>{item.name}</Link>
                {item.provenance !== "real" ? ` (${item.provenance})` : ""}
              </td>
              <td>
                {item.decision ?? "not assessed"}
                {item.dimensions ? `; ${Object.entries(item.dimensions).map(([k, v]) => `${k.replace("_", " ")} ${v}`).join(", ")}` : ""}
              </td>
              <td>{item.qualifies ? "qualifies" : item.reasons.join(", ")}</td>
              <td>
                {canEdit ? (
                  <CandidateActions campaignId={campaign.id} revision={campaign.revision} item={item} canApprove={open && item.qualifies && !campaign.approval_blocked_reason && campaign.offer_current} />
                ) : (
                  item.stage ?? ""
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {changed ? <p role="alert">The candidate list changed since the first page; showing it again from the start.</p> : null}
      <nav aria-label="Candidate pages">
        Candidates {preview.items.length ? shownFrom + 1 : 0}–{shownFrom + preview.items.length} of {preview.total}{" "}
        {shownFrom > 0 ? (
          <Link href={`/campaigns/${campaign.id}?cursor=${Math.max(0, shownFrom - PAGE_SIZE)}&digest=${preview.preview_digest}`}>Previous candidates</Link>
        ) : null}{" "}
        {preview.next_cursor !== null ? (
          <Link href={`/campaigns/${campaign.id}?cursor=${preview.next_cursor}&digest=${preview.preview_digest}`}>Next candidates</Link>
        ) : null}
      </nav>
      <h2>Decisions</h2>
      <ul aria-label="Campaign decisions">
        {campaign.members.map((m) => (
          <li key={m.account_id}>
            {m.name}: {m.stage.replaceAll("_", " ")} ({m.reason}){m.stale.length ? `; stale: ${m.stale.join(", ")}` : ""}; {karachiTime(m.decided_at)}
            {m.stage === "approved_for_drafting" ? (
              <>
                {" "}
                <Link href={`/campaigns/${campaign.id}/accounts/${m.account_id}`}>Draft Studio</Link>
              </>
            ) : null}
          </li>
        ))}
      </ul>
      <h2>Audit</h2>
      {campaign.audit.length === 0 ? (
        <p>No audit entries yet.</p>
      ) : (
        <ol aria-label="Campaign audit">
          {campaign.audit.map((a, i) => (
            <li key={`${a.recorded_at}-${i}`}>
              {karachiTime(a.recorded_at)}: {a.action_type.replace("campaign.", "").replaceAll("_", " ")} by {a.actor ?? "unknown user"}
              {auditSummary(a) ? ` (${auditSummary(a)})` : ""}
            </li>
          ))}
        </ol>
      )}
      <section aria-labelledby="dry-run">
        <h2 id="dry-run">Dry run</h2>
        <p>
          <strong>{SIMULATION_LABEL}.</strong> A dry run re-checks up to 30 candidates against current approvals, permission and
          policy, and records simulated outcomes only. There is no real transport.
        </p>
        {me.role !== "observer" ? <DryRun campaignId={campaign.id} scenarios={SCENARIOS} /> : null}
        {runs.length > 0 ? (
          <ul aria-label="Dry runs">
            {runs.map((r) => (
              <li key={r.id}>
                <Link href={`/campaigns/${campaign.id}/simulations/${r.id}`}>
                  {r.scenario.replaceAll("_", " ")} — {r.status}
                </Link>{" "}
                ({karachiTime(r.created_at)}; {r.considered} considered)
              </li>
            ))}
          </ul>
        ) : (
          <p>No dry runs yet.</p>
        )}
      </section>
    </main>
  );
}
