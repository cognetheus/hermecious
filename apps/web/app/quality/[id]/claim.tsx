import Link from "next/link";

import { safeHttpsUrl } from "../../../lib/discovery";
import type { EvalItem } from "../../../lib/evaluation";

// One frozen displayed claim. Its text comes from evidence (possibly Urdu or hostile markup) and is only ever
// rendered as a React text node; source links are shown only for https URLs.
export function ClaimSummary({ item }: { item: EvalItem }) {
  const links = item.citations.map((c) => safeHttpsUrl(c.source_url ?? null)).filter((u): u is string => u !== null);
  return (
    <>
      <p>
        <strong>{item.item_kind}</strong> on <Link href={`/accounts/${item.account_id}`}>account</Link>
        {item.real_provenance ? "" : " (synthetic)"}: {item.display_text}
      </p>
      <p>
        Evidence at freeze: {item.eligibility_at_freeze}; verdict: {item.verdict ?? "not reviewed"}
        {item.remediation_fact_id ? "; withdrawn as fact (correction recorded)" : ""}
      </p>
      {links.map((link) => (
        <p key={link}>
          Source:{" "}
          <a href={link} rel="noopener noreferrer nofollow" target="_blank">
            {link}
          </a>
        </p>
      ))}
    </>
  );
}
