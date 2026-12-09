import { describe, expect, it } from "vitest";

import { auditSummary, editFromForm, targetFromForm } from "../lib/campaigns";

describe("campaign targeting form", () => {
  it("sends minimums, localities and every budget, not only decisions", () => {
    const form = new FormData();
    form.set("decision-investigate", "on");
    form.set("minimum-need_evidence", "moderate");
    form.set("minimum-customer_fit", "");
    form.set("localities_include", " Gulberg , Johar Town,, ");
    form.set("localities_exclude", "DHA");
    form.set("preview_limit", "5");
    form.set("approvals_per_day", "3");
    form.set("drafts_per_day", "2");
    const { rules, budgets } = targetFromForm(form);
    expect(rules.decisions).toEqual(["investigate"]);
    expect(rules.minimums).toEqual({ customer_fit: null, need_evidence: "moderate", accessibility: null, delivery_fit: null });
    expect(rules.localities_include).toEqual(["Gulberg", "Johar Town"]);
    expect(rules.localities_exclude).toEqual(["DHA"]);
    expect(budgets).toEqual({ preview_limit: 5, approvals_per_day: 3, drafts_per_day: 2 });
  });

  it("falls back to contact_now when no decision is ticked", () => {
    expect(targetFromForm(new FormData()).rules.decisions).toEqual(["contact_now"]);
  });
});

describe("campaign edit form", () => {
  const loaded = {
    revision: 4,
    rules: {
      decisions: ["contact_now"],
      minimums: { customer_fit: null, need_evidence: null, accessibility: null, delivery_fit: null },
      localities_include: [],
      localities_exclude: [],
      exclude_account_ids: ["8d5f8b3c-2d1e-4c43-9d43-1c7c2a1b0e11"],
    },
  };

  it("keeps accounts excluded by id when the operator saves a targeting change", () => {
    const form = new FormData();
    form.set("decision-contact_now", "on");
    form.set("localities_exclude", "DHA");
    form.set("minimum-need_evidence", "moderate");
    const body = editFromForm(form, loaded);
    expect(body.rules.exclude_account_ids).toEqual(["8d5f8b3c-2d1e-4c43-9d43-1c7c2a1b0e11"]);
    expect(body.rules.localities_exclude).toEqual(["DHA"]);
    expect(body.rules.minimums?.need_evidence).toBe("moderate");
  });

  it("sends the revision the form was rendered from, so a concurrent change gives 409", () => {
    const body = editFromForm(new FormData(), loaded);
    expect(body.expected_revision).toBe(4);
    expect(body.repin_offer).toBe(false);
  });
});

describe("campaign audit line", () => {
  it("keeps plain values as text and skips nested objects", () => {
    const line = auditSummary({
      action_type: "campaign.candidate_excluded",
      actor: "operator user",
      actor_user_id: "u",
      recorded_at: "2026-12-09T00:00:00+00:00",
      details: { account_id: "a1", before: "approved_for_drafting", reason: "<script>x</script>", nested: { k: 1 } },
    });
    expect(line).toBe("account id: a1; before: approved_for_drafting; reason: <script>x</script>");
  });
});
