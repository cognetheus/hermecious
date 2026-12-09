"use client";

import { useRouter } from "next/navigation";
import { type FormEvent, useMemo, useState } from "react";

import { type Budgets, editFromForm, type PreviewItem, type TargetRules } from "../../../lib/campaigns";
import { newKey } from "../../../lib/discovery";
import { errorMessage, postJson } from "../../../lib/mutate";
import TargetFields from "../target-fields";

function useRun() {
  const router = useRouter();
  const [message, setMessage] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  async function run(call: () => Promise<{ ok: boolean; data: unknown }>, success: string) {
    setPending(true);
    setMessage(null);
    try {
      const result = await call();
      setMessage(result.ok ? success : errorMessage(result.data));
      if (result.ok) router.refresh();
    } finally {
      setPending(false);
    }
  }
  return { message, pending, run };
}

export function CandidateActions({ campaignId, revision, item, canApprove }: { campaignId: string; revision: number; item: PreviewItem; canApprove: boolean }) {
  const { message, pending, run } = useRun();
  const keys = useMemo(
    () => ({ approve: newKey("approve"), exclude: newKey("exclude") }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [item.item_digest],
  );
  return (
    <span>
      {item.stage ? `${item.stage.replaceAll("_", " ")} ` : null}
      {canApprove && item.stage === null ? (
        <button
          type="button"
          disabled={pending}
          onClick={() =>
            run(
              () => postJson(`/api/v1/campaigns/${campaignId}/candidates/${item.account_id}/approve`, { expected_revision: revision, item_digest: item.item_digest, idempotency_key: keys.approve }),
              "Approved for drafting review",
            )
          }
        >
          Approve for drafting
        </button>
      ) : null}{" "}
      {item.stage !== "excluded" ? (
        <button
          type="button"
          disabled={pending}
          onClick={() =>
            run(
              () => postJson(`/api/v1/campaigns/${campaignId}/candidates/${item.account_id}/exclude`, { reason: "Reviewer excluded this school", idempotency_key: keys.exclude }),
              "Excluded",
            )
          }
        >
          Exclude
        </button>
      ) : null}{" "}
      <span role="status" aria-live="polite">
        {message}
      </span>
    </span>
  );
}

export function Lifecycle({ campaignId, status, mode }: { campaignId: string; status: string; mode: string }) {
  const { message, pending, run } = useRun();
  const act = (action: string) =>
    run(async () => {
      const current = await fetch(`/api/v1/campaigns/${campaignId}`, { cache: "no-store" });
      const { revision } = (await current.json()) as { revision: number };
      return postJson(`/api/v1/campaigns/${campaignId}/${action}`, { expected_revision: revision });
    }, `Campaign ${action}d`);
  return (
    <p>
      {mode === "live" && (status === "draft" || status === "paused") ? (
        <button type="button" disabled={pending} onClick={() => act("activate")}>
          Activate internal planning
        </button>
      ) : null}{" "}
      {status === "draft" || status === "active" ? (
        <>
          <button type="button" disabled={pending} onClick={() => act("pause")}>
            Pause campaign
          </button>
          {mode === "fixture" ? " (a paused fixture campaign cannot approve or draft again; only cancel remains)" : ""}
        </>
      ) : null}{" "}
      {status !== "cancelled" ? (
        <button type="button" disabled={pending} onClick={() => act("cancel")}>
          Cancel campaign
        </button>
      ) : null}{" "}
      <span role="status" aria-live="polite">
        {message}
      </span>
    </p>
  );
}

export function EditCampaign({ campaignId, revision, rules, budgets }: { campaignId: string; revision: number; rules: TargetRules; budgets: Budgets }) {
  const { message, pending, run } = useRun();
  const excluded = rules.exclude_account_ids?.length ?? 0;
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    // The edit applies to the revision this form was rendered from: if someone changed the campaign since, the API
    // refuses (409) and the operator reloads instead of overwriting their change. Rules the form does not show
    // (accounts excluded by id) are carried over unchanged.
    await run(
      () => postJson(`/api/v1/campaigns/${campaignId}`, editFromForm(form, { rules, revision }), "PATCH"),
      "Campaign updated (approved members whose rules or offer changed are now stale)",
    );
  }
  return (
    <form onSubmit={submit} aria-label="Edit targeting">
      <TargetFields prefix="edit-" rules={rules} budgets={budgets} />
      {excluded ? <p>{excluded} school account(s) excluded by id stay excluded; saving keeps them.</p> : null}
      <p>
        <input id="edit-repin" name="repin_offer" type="checkbox" />{" "}
        <label htmlFor="edit-repin">Re-pin the offer&apos;s current published revision</label>
      </p>
      <button type="submit" disabled={pending}>
        Save targeting
      </button>{" "}
      <span role="status" aria-live="polite">
        {message}
      </span>
    </form>
  );
}

export function DryRun({ campaignId, scenarios }: { campaignId: string; scenarios: readonly string[] }) {
  const router = useRouter();
  const [scenario, setScenario] = useState("all_allow");
  const [message, setMessage] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  async function start() {
    setPending(true);
    setMessage(null);
    try {
      const result = await postJson(`/api/v1/campaigns/${campaignId}/simulations`, { scenario, idempotency_key: newKey("dryrun") });
      if (result.ok) router.push(`/campaigns/${campaignId}/simulations/${(result.data as { id: string }).id}`);
      else setMessage(errorMessage(result.data));
    } finally {
      setPending(false);
    }
  }
  return (
    <p>
      <label htmlFor="dry-run-scenario">Scenario</label>{" "}
      <select id="dry-run-scenario" value={scenario} onChange={(e) => setScenario(e.target.value)}>
        {scenarios.map((s) => (
          <option key={s} value={s}>
            {s.replaceAll("_", " ")}
          </option>
        ))}
      </select>{" "}
      <button type="button" disabled={pending} onClick={start}>
        Dry Run
      </button>{" "}
      <span role="status" aria-live="polite">
        {message}
      </span>
    </p>
  );
}
