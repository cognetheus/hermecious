import Link from "next/link";

import { karachiTime } from "../../../../lib/accounts";
import { reasonText, type RunCandidate, safeHttpsUrl } from "../../../../lib/discovery";
import { MatchActions, ReviewActions } from "./run-actions";

// One staged listing. Every string is rendered as React text (escaped); the local-script name is marked Urdu/RTL.
export function Candidate({ item, runId, canEdit }: { item: RunCandidate; runId: string; canEdit: boolean }) {
  const link = safeHttpsUrl(item.source_url);
  return (
    <article aria-label={`Listing ${item.display_name}`}>
      <h3 lang="und">{item.display_name}</h3>
      {item.name_local ? (
        <p>
          Local-script name: <span lang="ur" dir="rtl">{item.name_local}</span>
        </p>
      ) : null}
      <p>
        <strong>Unverified listing</strong>; review: {item.review_status}
        {item.account_id ? (
          <>
            {" "}
            (<Link href={`/accounts/${item.account_id}`}>open account</Link>)
          </>
        ) : null}
      </p>
      <p>
        {item.city}, {item.locality ?? "locality unknown"}
        {item.location_precision === "area_center" ? "; map point is an area centre, not an address" : ""}
      </p>
      <p>
        Source: {item.provider} <code>{item.external_key}</code>
        {link ? (
          <>
            {" "}
            (<a href={link} rel="noopener noreferrer nofollow" target="_blank">source record</a>)
          </>
        ) : (
          " (no source link)"
        )}
        ; observed {karachiTime(item.observed_at)} (Asia/Karachi)
        {item.upstream_timestamp ? `; upstream data as of ${karachiTime(item.upstream_timestamp)}` : ""}; rights{" "}
        {item.rights_policy_version}
        {item.expires_at ? `; ${item.expired ? "EXPIRED" : "expires"} ${karachiTime(item.expires_at)}` : ""}
      </p>
      {item.attribution ? <p>{item.attribution}</p> : null}
      <p>Unknown (not researched): {item.unknowns.join(", ")}.</p>
      {item.matches.length > 0 ? (
        <section aria-label={`Possible matches for ${item.display_name}`}>
          <h4>Possible same campus (needs a human decision)</h4>
          <ul>
            {item.matches.map((m) => (
              <li key={m.suggestion_id}>
                {m.counterpart_kind === "account" ? "Account" : "Listing"} “{m.counterpart_name ?? m.counterpart_id}”:{" "}
                {m.resolution === "suggest_review" ? "possible match" : "not enough evidence"} (
                {m.reason_codes.map(reasonText).join("; ")}); status {m.status}
                {canEdit ? <MatchActions match={m} /> : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
      {canEdit ? <ReviewActions runId={runId} item={item} /> : null}
    </article>
  );
}
