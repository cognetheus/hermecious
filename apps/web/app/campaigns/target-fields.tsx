import { type Budgets, DIMENSIONS, MIN_LEVELS, type TargetRules } from "../../lib/campaigns";

// Shared targeting and budget fields for creating and editing a campaign (campaign-rules-1.0, ADR-020).
// Field names are read back by targetFromForm(); `prefix` keeps element ids unique on a page.
export default function TargetFields({ prefix, rules, budgets }: { prefix: string; rules?: TargetRules; budgets?: Budgets }) {
  const decisions = rules?.decisions ?? ["contact_now"];
  return (
    <>
      <fieldset>
        <legend>Target decisions (Lahore schools only)</legend>
        <input id={`${prefix}decision-contact_now`} name="decision-contact_now" type="checkbox" defaultChecked={decisions.includes("contact_now")} />{" "}
        <label htmlFor={`${prefix}decision-contact_now`}>contact now (research priority)</label>{" "}
        <input id={`${prefix}decision-investigate`} name="decision-investigate" type="checkbox" defaultChecked={decisions.includes("investigate")} />{" "}
        <label htmlFor={`${prefix}decision-investigate`}>investigate</label>
      </fieldset>
      <fieldset>
        <legend>Minimum per dimension (unknown never meets a minimum)</legend>
        {DIMENSIONS.map((d) => (
          <span key={d}>
            <label htmlFor={`${prefix}minimum-${d}`}>Minimum {d.replace("_", " ")}</label>{" "}
            <select id={`${prefix}minimum-${d}`} name={`minimum-${d}`} defaultValue={rules?.minimums?.[d] ?? ""}>
              <option value="">none</option>
              {MIN_LEVELS.map((level) => (
                <option key={level} value={level}>
                  {level}
                </option>
              ))}
            </select>{" "}
          </span>
        ))}
      </fieldset>
      <p>
        <label htmlFor={`${prefix}localities-include`}>Only these localities (comma-separated, optional)</label>{" "}
        <input id={`${prefix}localities-include`} name="localities_include" defaultValue={(rules?.localities_include ?? []).join(", ")} />{" "}
        <label htmlFor={`${prefix}localities-exclude`}>Exclude localities (comma-separated)</label>{" "}
        <input id={`${prefix}localities-exclude`} name="localities_exclude" defaultValue={(rules?.localities_exclude ?? []).join(", ")} />
      </p>
      <p>
        <label htmlFor={`${prefix}approvals`}>Approvals per day (local planning budget, max 10)</label>{" "}
        <input id={`${prefix}approvals`} name="approvals_per_day" type="number" min={0} max={10} defaultValue={budgets?.approvals_per_day ?? 10} />{" "}
        <label htmlFor={`${prefix}drafts`}>Drafts per day (max 10)</label>{" "}
        <input id={`${prefix}drafts`} name="drafts_per_day" type="number" min={0} max={10} defaultValue={budgets?.drafts_per_day ?? 10} />{" "}
        <label htmlFor={`${prefix}preview-limit`}>Qualifying shown in preview (max 30)</label>{" "}
        <input id={`${prefix}preview-limit`} name="preview_limit" type="number" min={1} max={30} defaultValue={budgets?.preview_limit ?? 30} />
      </p>
    </>
  );
}
