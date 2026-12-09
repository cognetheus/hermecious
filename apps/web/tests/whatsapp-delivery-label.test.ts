// P5.3 (ADR-028 §6, Batch 08 §0.1.5): an unknown outcome must never read as "not sent".
import { describe, expect, it } from "vitest";

import { deliveryLabel } from "../lib/whatsapp";

describe("deliveryLabel", () => {
  it("never says 'not sent' for an indeterminate attempt", () => {
    const label = deliveryLabel(null, "indeterminate");
    expect(label).not.toContain("not sent");
    expect(label).toContain("possibly sent");
    expect(label).toContain("Meta dashboard");
  });

  it("shows a reservation as in flight with an unknown outcome", () => {
    const label = deliveryLabel(null, "reserved");
    expect(label).not.toContain("not sent");
    expect(label).toContain("outcome unknown");
  });

  it.each(["awaiting_confirmation", "denied", "expired", "cancelled", "definitively_rejected"])(
    "says 'not sent' only when no message can have left: %s",
    (state) => {
      expect(deliveryLabel(null, state)).toBe("not sent");
    },
  );

  it("treats an unrecognized state as unknown, not as not sent", () => {
    expect(deliveryLabel(null, "something_new")).toBe("unknown");
  });

  it("keeps acceptance distinct from delivery", () => {
    expect(deliveryLabel({ status: "accepted_unknown_delivery", conflict: null }, "provider_accepted")).toContain(
      "delivery unknown",
    );
    expect(deliveryLabel({ status: "read", conflict: null }, "provider_accepted")).toBe("read");
  });
});
