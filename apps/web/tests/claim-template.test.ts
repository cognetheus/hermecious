// P3.3 review_deferral default: never a literal date that lapses (audit T2).
import { describe, expect, it } from "vitest";

import { claimTemplate, CLAIM_TEMPLATES, DEFAULT_DEFERRAL_DAYS, karachiDate } from "../lib/accounts";

describe("claimTemplate", () => {
  it("defaults a review deferral to 90 days after today in Asia/Karachi", () => {
    expect(DEFAULT_DEFERRAL_DAYS).toBe(90);
    expect(claimTemplate("review_deferral", new Date("2026-10-23T07:00:00Z"))).toEqual({
      reason: "asked_to_reconnect_later",
      until: "2027-01-21",
    });
  });

  it("uses the Asia/Karachi calendar day, not UTC", () => {
    // 2027-01-30T19:00Z is already 2027-01-31 00:00 in Asia/Karachi (UTC+5).
    expect(karachiDate(new Date("2027-01-30T18:59:00Z"))).toBe("2027-01-30");
    expect(karachiDate(new Date("2027-01-30T19:00:00Z"))).toBe("2027-01-31");
    expect(claimTemplate("review_deferral", new Date("2027-01-30T19:00:00Z")).until).toBe("2027-05-01");
  });

  it("is always after today, whatever the current date", () => {
    const now = new Date();
    const until = String(claimTemplate("review_deferral", now).until);
    expect(until > karachiDate(now)).toBe(true);
  });

  it("leaves other templates unchanged and does not mutate the shared table", () => {
    expect(claimTemplate("campus_count")).toEqual({ count: 1 });
    expect(claimTemplate("not_a_claim")).toEqual({});
    claimTemplate("review_deferral");
    expect(CLAIM_TEMPLATES.review_deferral).toEqual({ reason: "asked_to_reconnect_later" });
  });
});
