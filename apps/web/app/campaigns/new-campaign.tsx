"use client";

import { useRouter } from "next/navigation";
import { type FormEvent, useState } from "react";

import { targetFromForm } from "../../lib/campaigns";
import { errorMessage, postJson } from "../../lib/mutate";
import TargetFields from "./target-fields";

export default function NewCampaign({ offers }: { offers: { id: string; code: string }[] }) {
  const router = useRouter();
  const [message, setMessage] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const district = String(form.get("district") ?? "").trim();
    setPending(true);
    try {
      const result = await postJson("/api/v1/campaigns", {
        name: String(form.get("name") ?? ""),
        offer_id: String(form.get("offer_id") ?? ""),
        mode: String(form.get("mode") ?? "live"),
        ...(district ? { district } : {}),
        ...targetFromForm(form),
      });
      if (result.ok) {
        router.push(`/campaigns/${(result.data as { id: string }).id}`);
        return;
      }
      setMessage(errorMessage(result.data));
    } finally {
      setPending(false);
    }
  }
  if (offers.length === 0) return <p>Publish an offer first: campaigns attach to a published offer revision.</p>;
  return (
    <form onSubmit={submit} aria-label="New campaign">
      <p>
        <label htmlFor="campaign-name">Campaign name</label>{" "}
        <input id="campaign-name" name="name" required minLength={3} maxLength={120} />
      </p>
      <p>
        <label htmlFor="campaign-offer">Published offer</label>{" "}
        <select id="campaign-offer" name="offer_id">
          {offers.map((o) => (
            <option key={o.id} value={o.id}>
              {o.code}
            </option>
          ))}
        </select>{" "}
        <label htmlFor="campaign-mode">Mode</label>{" "}
        <select id="campaign-mode" name="mode" defaultValue="live">
          <option value="live">live (needs a passed evidence evaluation)</option>
          <option value="fixture">fixture (synthetic test data only)</option>
        </select>
      </p>
      <p>
        <label htmlFor="campaign-district">District label (optional; does not filter: use localities)</label>{" "}
        <input id="campaign-district" name="district" maxLength={160} />
      </p>
      <TargetFields prefix="new-" />
      <button type="submit" disabled={pending}>
        Create campaign
      </button>{" "}
      {message ? <span role="alert">{message}</span> : null}
    </form>
  );
}
