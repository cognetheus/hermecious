import { describe, expect, it } from "vitest";

import { CONTENT_LABEL } from "../lib/inbox";

describe("inbound content labels", () => {
  it("labels an empty or invalid text payload as such, never as a missing content key", () => {
    expect(CONTENT_LABEL.empty).toBe("Empty or invalid text payload (nothing to show)");
    expect(CONTENT_LABEL.empty).not.toMatch(/content key/);
    expect(CONTENT_LABEL.not_retained).toMatch(/no content key/);
  });

  it("has a distinct label for every state the API returns", () => {
    const states = ["not_retained", "expired", "unreadable", "not_text", "empty"] as const;
    const labels = states.map((state) => CONTENT_LABEL[state]);
    expect(new Set(labels).size).toBe(states.length);
    expect(labels.every((label) => label.length > 0)).toBe(true);
    expect(CONTENT_LABEL.available).toBe("");
  });
});
