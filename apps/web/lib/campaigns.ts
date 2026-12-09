// Campaign planning (P4.1). Internal planning only: nothing here authorizes contact.

export const NO_CONTACT = "Channel permission not checked — do not contact from this screen.";

export const DIMENSIONS = ["customer_fit", "need_evidence", "accessibility", "delivery_fit"] as const;
export const MIN_LEVELS = ["strong", "moderate", "weak"] as const;
export const PAGE_SIZE = 30;

export type CampaignSummary = { id: string; name: string; status: string; mode: "live" | "fixture"; revision: number; created_at: string };

export type Member = { account_id: string; name: string; stage: "approved_for_drafting" | "excluded"; reason: string; stale: string[]; drafting_blocked: boolean; decided_at: string };

export type TargetRules = {
  decisions: string[];
  minimums?: Partial<Record<(typeof DIMENSIONS)[number], string | null>>;
  localities_include?: string[];
  localities_exclude?: string[];
  exclude_account_ids?: string[];
};

export type Budgets = { preview_limit: number; approvals_per_day: number; drafts_per_day: number };

export type AuditEntry = { action_type: string; actor: string | null; actor_user_id: string; recorded_at: string; details: Record<string, unknown> };

export type CampaignView = CampaignSummary & {
  offer_id: string;
  capability_version: string;
  offer_current: boolean;
  district: string | null;
  rules: TargetRules;
  budgets: Budgets;
  usage: Record<string, number>;
  members: Member[];
  audit: AuditEntry[];
  approval_blocked_reason: string | null;
};

export type PreviewItem = {
  account_id: string;
  name: string;
  locality: string | null;
  provenance: string;
  qualifies: boolean;
  reasons: string[];
  decision: string | null;
  dimensions: Record<string, string> | null;
  stage: string | null;
  item_digest: string;
};

export type Preview = {
  preview_digest: string;
  total: number;
  qualifying: number;
  items: PreviewItem[];
  next_cursor: number | null;
  approval_blocked_reason: string | null;
  mode: string;
};

/** Comma-separated place names from a text input: trimmed, empty entries dropped. */
export function places(value: FormDataEntryValue | null): string[] {
  return String(value ?? "")
    .split(",")
    .map((p) => p.trim())
    .filter(Boolean);
}

/** Targeting rules and budgets from the shared form fields (see TargetFields). */
export function targetFromForm(form: FormData): { rules: TargetRules; budgets: Budgets } {
  const decisions = ["contact_now", "investigate"].filter((d) => form.get(`decision-${d}`) === "on");
  const minimums = Object.fromEntries(DIMENSIONS.map((d) => [d, String(form.get(`minimum-${d}`) ?? "") || null]));
  return {
    rules: {
      decisions: decisions.length ? decisions : ["contact_now"],
      minimums,
      localities_include: places(form.get("localities_include")),
      localities_exclude: places(form.get("localities_exclude")),
    },
    budgets: {
      preview_limit: Number(form.get("preview_limit") ?? 30),
      approvals_per_day: Number(form.get("approvals_per_day") ?? 10),
      drafts_per_day: Number(form.get("drafts_per_day") ?? 10),
    },
  };
}

/**
 * The PATCH body for the edit form. It starts from the rules the form was rendered from, so fields the form does not
 * show (exclude_account_ids) are kept, never cleared by a save. expected_revision is the revision the form was
 * rendered from, so a concurrent change gives 409 (reload) instead of being overwritten.
 */
export function editFromForm(form: FormData, loaded: { rules: TargetRules; revision: number }) {
  const target = targetFromForm(form);
  return {
    expected_revision: loaded.revision,
    rules: { ...loaded.rules, ...target.rules },
    budgets: target.budgets,
    repin_offer: form.get("repin_offer") === "on",
  };
}

/** One plain-text line per audit entry (React escapes it; nothing is rendered as markup). */
export function auditSummary(entry: AuditEntry): string {
  const parts: string[] = [];
  for (const key of ["account_id", "before", "after", "reason", "mode", "revision"]) {
    const value = entry.details[key];
    if (value !== undefined && value !== null && typeof value !== "object") parts.push(`${key.replace("_", " ")}: ${String(value)}`);
  }
  return parts.join("; ");
}
