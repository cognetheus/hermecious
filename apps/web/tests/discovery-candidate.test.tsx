// @vitest-environment jsdom
// P2.4 RUN-09 (UI half): a staged listing with an Urdu name, markup and a long name renders as inert text, with the
// local-script name marked Urdu/RTL. The component is the real listing card; nothing is fetched.
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Candidate } from "../app/discovery/runs/[id]/candidate";
import { isActive, type RunCandidate, statusLabel } from "../lib/discovery";

vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));

const URDU = "مصنوعی لاہور اسکول <b>ٹیسٹ</b>";
const LONG = `Synthetic ${"Long Name School ".repeat(14)}`.trim().slice(0, 250);

function item(overrides: Partial<RunCandidate> = {}): RunCandidate {
  return {
    candidate_id: "cand-1",
    review_status: "pending",
    version: 1,
    account_id: null,
    linked_account_id: null,
    review_note: null,
    provider: "osm_overpass_schools",
    external_key: "node/9002",
    display_name: `${LONG} <img src=x onerror=alert(1)>`,
    name_local: URDU,
    city: "Lahore",
    locality: null,
    location_precision: "point",
    source_url: "javascript:alert(1)",
    observed_at: "2026-10-23T07:00:00+00:00",
    upstream_timestamp: null,
    rights_policy_version: "osm-odbl-2026-10",
    attribution: "© OpenStreetMap contributors",
    expires_at: null,
    expired: false,
    unknowns: ["ownership", "decision_authority"],
    matches: [],
    ...overrides,
  };
}

afterEach(cleanup);

describe("discovery listing card", () => {
  it("marks the local-script name as Urdu, right-to-left, and keeps markup as literal text", () => {
    const { container } = render(<Candidate item={item()} runId="run-1" canEdit={false} />);
    const urdu = screen.getByText(URDU);
    expect(urdu.tagName).toBe("SPAN");
    expect(urdu.getAttribute("lang")).toBe("ur");
    expect(urdu.getAttribute("dir")).toBe("rtl");
    expect(urdu.textContent).toContain("<b>");
    expect(container.querySelector("b")).toBeNull(); // no injected element
    expect(container.querySelector("img")).toBeNull();
  });

  it("renders a long name in full as text and never links a non-https source", () => {
    const { container } = render(<Candidate item={item()} runId="run-1" canEdit={false} />);
    const heading = screen.getByRole("heading", { level: 3 });
    expect(heading.textContent).toBe(`${LONG} <img src=x onerror=alert(1)>`);
    expect(screen.getByRole("article").getAttribute("aria-label")).toBe(`Listing ${LONG} <img src=x onerror=alert(1)>`);
    expect(container.querySelector("a[href^='javascript']")).toBeNull();
    expect(screen.getByText(/no source link/)).toBeTruthy();
    expect(screen.queryAllByRole("button")).toHaveLength(0); // observer view: no review controls
  });
});

describe("run status", () => {
  const base = { truncated: false, partial_reason: null, error_code: null };

  it("stops polling and says so when a running run's worker is gone", () => {
    const lost = { ...base, status: "running" as const, job_status: "dead" };
    expect(isActive(lost)).toBe(false);
    expect(statusLabel(lost)).toMatch(/worker was lost/);
  });

  it("keeps polling a running run whose job is still alive", () => {
    for (const job_status of ["running", "retry_wait", "pending"]) {
      const live = { ...base, status: "running" as const, job_status };
      expect(isActive(live)).toBe(true);
      expect(statusLabel(live)).toBe("Running");
    }
  });
});
