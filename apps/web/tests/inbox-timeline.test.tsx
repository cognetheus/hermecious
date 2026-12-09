// @vitest-environment jsdom
// P5.4 / P6.1 (audit G15): the conversation timeline's TEST outbound entry and intent note, rendered for real.
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { IntentNote, OutboundItem } from "../app/inbox/whatsapp/[id]/timeline";
import type { Intent, OutboundEntry } from "../lib/inbox";

vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));

afterEach(cleanup);

const SENT: OutboundEntry = {
  type: "test_outbound",
  id: "send-1",
  at: "2026-10-23T07:00:00+00:00",
  state: "provider_accepted",
  template: { name: "hermecious_test_ping", language: "en_US", category: "UTILITY" },
  provider_message_id: "wamid.SYNTEST1",
  error_class: null,
  delivery: { status: "accepted_unknown_delivery", conflict: null },
  statuses: [],
  provenance: "provider_test",
};

const INTENT: Intent = {
  observation_id: "obs-1",
  primary_intent: "ambiguous",
  secondary_intents: [],
  safety_flags: [],
  language: "english",
  confidence: "low",
  requires_human_review: true,
  recommended_action: "manual_triage",
  evidence: [],
  reason_codes: ["opt_out_quoted_or_reported"],
  classifier_version: "intent-rules-1.3",
  model_version: null,
  notice: "For human review only. Not a prediction of a sale and not an action.",
  review: null,
};

function outbound(entry: OutboundEntry) {
  render(
    <ol>
      <OutboundItem entry={entry} />
    </ol>,
  );
  return screen.getByRole("listitem", { name: "TEST outbound message" });
}

describe("TEST outbound entry", () => {
  it("labels the send as a TEST and says that delivery is not confirmed without a signed status", () => {
    const item = outbound(SENT);
    expect(item.textContent).toContain("TEST outbound");
    expect(item.textContent).toContain("template hermecious_test_ping (en_US, UTILITY) · provider accepted");
    expect(item.textContent).toContain("Delivery: accepted by Meta, delivery not confirmed by any webhook");
    expect(screen.queryByRole("list", { name: "Signed webhook statuses" })).toBeNull();
  });

  it("shows the signed status history, a conflict and the error class", () => {
    const item = outbound({
      ...SENT,
      state: "definitively_rejected",
      error_class: "provider_rejected",
      delivery: { status: "failed", conflict: "failed_after_delivered" },
      statuses: [
        { status: "delivered", at: "2026-10-23T07:01:00+00:00", error_code: null, provenance: "signed_webhook" },
        { status: "failed", at: "2026-10-23T07:02:00+00:00", error_code: "131026", provenance: "signed_webhook" },
      ],
    });
    expect(item.textContent).toContain("· error: provider_rejected");
    expect(item.textContent).toContain("Delivery: failed (conflict: failed after delivered)");
    const history = within(screen.getByRole("list", { name: "Signed webhook statuses" })).getAllByRole("listitem");
    expect(history.map((li) => li.textContent)).toEqual([
      expect.stringMatching(/^delivered at /),
      expect.stringMatching(/^failed at .*\(error 131026\)$/),
    ]);
  });
});

describe("intent note", () => {
  it("shows the review need, the reason codes in plain words, and each span's rule next to its quote", () => {
    render(
      <IntentNote
        messageId="m-1"
        intent={{
          ...INTENT,
          primary_intent: "opt_out",
          safety_flags: ["explicit_opt_out"],
          reason_codes: ["opt_out_negated"],
          evidence: [{ start: 0, end: 4, text: "STOP", reason: "opt_out:0" }],
        }}
      />,
    );
    const note = screen.getByRole("region", { name: "Intent for review" });
    expect(note.textContent).toContain("Needs human review");
    expect(note.textContent).toContain("Why: stop word ignored: negated");
    const span = within(screen.getByRole("list", { name: "Evidence" })).getByRole("listitem");
    expect(span.querySelector("q")?.textContent).toBe("STOP");
    expect(span.textContent).toBe("STOP · rule opt out 0");
  });

  it("says when a stop word was discounted, and when no review flag was raised", () => {
    render(<IntentNote messageId="m-1" intent={INTENT} />);
    expect(screen.getByRole("region", { name: "Intent for review" }).textContent).toContain(
      "Why: stop word ignored: quoted or reported",
    );
    cleanup();
    render(
      <IntentNote
        messageId="m-1"
        intent={{ ...INTENT, primary_intent: "interested", confidence: "high", requires_human_review: false, reason_codes: [] }}
      />,
    );
    const note = screen.getByRole("region", { name: "Intent for review" });
    expect(note.textContent).toContain("No review flag raised by the classifier");
    expect(note.textContent).not.toContain("Why:");
  });

  it("never invents a quote once the message text has expired", () => {
    render(<IntentNote messageId="m-1" intent={{ ...INTENT, evidence: [{ start: 0, end: 4, reason: "opt_out:0" }] }} />);
    const span = within(screen.getByRole("list", { name: "Evidence" })).getByRole("listitem");
    expect(span.textContent).toContain("quote unavailable (the message text is no longer kept)");
    expect(span.querySelector("q")).toBeNull();
  });
});
