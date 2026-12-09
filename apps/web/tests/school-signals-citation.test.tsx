// @vitest-environment jsdom
// P3.2 audit (G09/F093): a brief citation shows the provider's required attribution, and nothing when there is none.
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { CitationItem } from "../app/accounts/[id]/school-signals";
import type { Citation } from "../lib/signals";

vi.mock("next/headers", () => ({ cookies: vi.fn() }));
vi.mock("next/navigation", () => ({ redirect: vi.fn(), useRouter: () => ({ refresh: vi.fn() }) }));

const OSM_CREDIT = "© OpenStreetMap contributors, ODbL 1.0 (https://www.openstreetmap.org/copyright)";

function citation(attribution: string | null): Citation {
  return {
    claim_type: "school_levels",
    verification_status: "source_supported",
    observed_at: "2026-10-23T07:00:00+00:00",
    superseded: false,
    has_excerpt: false,
    source: {
      provider: "osm_overpass_schools",
      source_url: "https://www.openstreetmap.org/node/987654",
      storage_class: "metadata_only",
      expires_at: null,
      expired: false,
      attribution,
    },
  };
}

afterEach(cleanup);

describe("CitationItem", () => {
  it("renders the provider's attribution next to the cited source", () => {
    render(
      <ul>
        <CitationItem id="fact-1" citation={citation(OSM_CREDIT)} />
      </ul>,
    );
    expect(screen.getByRole("listitem").textContent).toContain(OSM_CREDIT);
  });

  it("renders no attribution text when the provider requires none", () => {
    render(
      <ul>
        <CitationItem id="fact-2" citation={citation(null)} />
      </ul>,
    );
    expect(screen.getByRole("listitem").textContent).not.toContain("OpenStreetMap contributors");
  });
});
