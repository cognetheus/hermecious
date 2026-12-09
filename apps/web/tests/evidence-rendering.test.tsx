// @vitest-environment jsdom
// P3.4 EVAL-09 (UI Urdu/XSS) and P3.3 QUALIFY-10 citations: evidence text is data, rendered as text only.
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { CitedFacts } from "../app/accounts/[id]/qualification";
import { ClaimSummary } from "../app/quality/[id]/claim";
import type { Fact } from "../lib/accounts";
import type { EvalItem } from "../lib/evaluation";

const HOSTILE = 'داخلہ جاری ہے <script>window.__pwned = 1</script><img src=x onerror="window.__pwned = 2">';

const ITEM: EvalItem = {
  id: "item-1",
  account_id: "acc-1",
  item_kind: "fact",
  display_text: `public_workflow_signal: area: admissions, signal: ${HOSTILE}`,
  citations: [
    { source_id: "s-1", provider: "first_party_website", source_url: "javascript:alert(1)" },
    { source_id: "s-2", provider: "first_party_website", source_url: "https://school.example/admissions" },
  ],
  real_provenance: false,
  eligibility_at_freeze: "usable",
  verdict: null,
  version: 1,
  remediation_fact_id: null,
};

function fact(id: string, overrides: Partial<Fact> = {}): Fact {
  return {
    id,
    claim_type: "campus_count",
    value: { count: 3 },
    verification_status: "source_supported",
    confidence_label: "moderate",
    observed_at: "2026-10-23T07:00:00+00:00",
    expires_at: null,
    is_stale: false,
    is_current: true,
    evidence_excerpt: null,
    evidence_excerpt_withheld_reason: null,
    source: {
      id: "s-1",
      provider: "first_party_website",
      source_url: "https://school.example/about",
      permitted_storage_class: "derived_only",
      rights_policy_version: "rights-2026-10-23",
      observed_at: "2026-10-22T07:00:00+00:00",
      expires_at: null,
    },
    supersedes_fact_id: null,
    superseded_by_fact_id: null,
    correction_reason: null,
    recorded_by: null,
    created_at: "2026-10-23T07:00:00+00:00",
    ...overrides,
  };
}

afterEach(() => cleanup());

describe("frozen evaluation claim (EVAL-09)", () => {
  it("renders Urdu and markup as inert text, and links only https sources", () => {
    const { container } = render(<ClaimSummary item={ITEM} />);
    expect(container.textContent).toContain("داخلہ جاری ہے");
    expect(container.textContent).toContain("<script>window.__pwned = 1</script>");
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect((window as unknown as { __pwned?: number }).__pwned).toBeUndefined();
    const links = Array.from(container.querySelectorAll("a")).map((a) => a.getAttribute("href"));
    expect(links).toContain("https://school.example/admissions");
    expect(links.some((href) => href?.startsWith("javascript:"))).toBe(false);
    expect(container.textContent).toContain("(synthetic)");
  });
});

describe("qualification citations (QUALIFY-10)", () => {
  it("lists each cited fact with its source instead of a bare count", () => {
    const facts = [fact("f-1"), fact("f-2", { claim_type: "hard_disqualifier", value: { reason: "school_closed" }, is_current: false })];
    render(<CitedFacts ids={["f-1", "f-2", "f-missing"]} facts={facts} label="Decision citations" />);
    const list = screen.getByRole("list", { name: "Decision citations" });
    const items = within(list).getAllByRole("listitem").map((li) => li.textContent);
    expect(items[0]).toContain("campus_count: count: 3 (Source-supported)");
    expect(items[0]).toContain("source first_party_website");
    expect(items[1]).toContain("hard_disqualifier: reason: school_closed (Source-supported, since corrected)");
    expect(items[2]).toBe("fact f-missing");
  });

  it("renders nothing when there is nothing cited", () => {
    const { container } = render(<CitedFacts ids={[]} facts={[]} label="Decision citations" />);
    expect(container.textContent).toBe("");
  });
});
