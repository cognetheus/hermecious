// P5.3 WhatsApp test-send diagnostics (ADR-028). Shapes mirror apps/api/app/whatsapp/test_sends.py.
export const REAL_SEND_LABEL = "This will send a REAL WhatsApp message to my registered test number.";

export type ConnectionStatus = {
  mode: "simulation" | "contract_test" | "provider_test" | "production";
  graph_version: string;
  bound: boolean;
  phone_number_id: string | null;
  matches_configuration: boolean;
  test_outbound_enabled: boolean;
  test_sending_available: boolean;
  live_outbound_enabled: boolean;
  production_outreach: string;
};

export type Template = {
  id: string;
  template_id: string;
  name: string;
  language: string;
  category: string;
  provider_status: string;
  supported: boolean;
  body_text: string | null;
  body_parameter_count: number;
  header_parameter_count: number;
  fetched_at: string;
  fresh: boolean;
  usable_for_test: boolean;
};

export type TestRecipient = { id: string; label: string; address: string; status: "active" | "revoked" };

export type Delivery = { status: string; conflict: string | null } | null;

export type TestSend = {
  id: string;
  state: string;
  delivery: Delivery;
  created_at: string;
  real_message: true;
  label: string;
  // Absent for observers (redacted view).
  template?: { name: string; language: string; category: string };
  parameters?: string[];
  preview_text?: string | null;
  recipient?: string | null;
  preview_digest?: string;
  expires_at?: string;
  denial_reason?: string | null;
  provider_message_id?: string | null;
  provider_message_status?: string | null;
  error_class?: string | null;
  provider_error_code?: string | null;
  confirmed_at?: string | null;
  template_checked_at?: string | null;
  accepted_at?: string | null;
  catalog_changed_since_preview?: boolean;
  audit?: { action: string; recorded_at: string; request_id: string | null }[];
  timeline?: { status: string; provider_timestamp: string; observed_at: string; error_code: string | null }[];
};

export type Preview = TestSend & { confirmation_nonce: string | null; replayed: boolean };

// States in which no Graph call was made, or Meta definitively refused it: only these may read "not sent".
const NOT_SENT_STATES = new Set(["awaiting_confirmation", "denied", "expired", "cancelled", "definitively_rejected"]);

/** Acceptance is not delivery: only a signed webhook moves a message past `accepted_unknown_delivery`.
 * An unknown outcome is never shown as "not sent" (ADR-028 §6): an indeterminate attempt may have reached the phone. */
export function deliveryLabel(delivery: Delivery, state: string): string {
  if (delivery === null) {
    if (state === "indeterminate") {
      return "unknown: possibly sent; check the test phone and the Meta dashboard before any new preview";
    }
    if (state === "reserved") return "in flight: outcome unknown";
    return NOT_SENT_STATES.has(state) ? "not sent" : "unknown";
  }
  if (delivery.status === "accepted_unknown_delivery") return "accepted by Meta, delivery unknown (no webhook yet)";
  return delivery.conflict ? `${delivery.status} (conflict: ${delivery.conflict})` : delivery.status;
}
