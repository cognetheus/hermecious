// Timeline entries of one WhatsApp conversation (P5.4 test outbound, P6.1 intent note). Rendered on the server by
// page.tsx; kept here so they can be rendered and checked on their own (tests/inbox-timeline.test.tsx).
import { karachiTime } from "../../../../lib/accounts";
import { deliveryText, type Intent, type OutboundEntry, reasonText, words } from "../../../../lib/inbox";
import { IntentReview } from "../actions";

export function IntentNote({ messageId, intent }: { messageId: string; intent: Intent }) {
  return (
    <section aria-label="Intent for review" style={{ borderLeft: "3px solid currentColor", paddingLeft: "0.5rem" }}>
      <p>
        Intent (for review): <strong>{words(intent.primary_intent)}</strong>
        {intent.secondary_intents.length > 0 ? ` · also ${intent.secondary_intents.map(words).join(", ")}` : ""} · confidence{" "}
        {intent.confidence} · {words(intent.language)} · suggested next step: {words(intent.recommended_action)} (nothing happens
        automatically)
      </p>
      <p>{intent.requires_human_review ? <strong>Needs human review</strong> : "No review flag raised by the classifier"}</p>
      {intent.safety_flags.length > 0 ? <p role="alert">Flags: {intent.safety_flags.map(words).join(", ")}</p> : null}
      {intent.reason_codes.length > 0 ? <p>Why: {intent.reason_codes.map(reasonText).join("; ")}</p> : null}
      {intent.evidence.length > 0 ? (
        <ul aria-label="Evidence">
          {intent.evidence.map((e) => (
            <li key={`${e.start}-${e.reason}`}>
              {e.text !== undefined ? (
                <q dir="auto">{e.text}</q>
              ) : (
                <em>quote unavailable (the message text is no longer kept)</em>
              )}{" "}
              · rule {words(e.reason.replace(":", " "))}
            </li>
          ))}
        </ul>
      ) : null}
      <p>
        <small>
          {intent.notice} Classifier {intent.classifier_version}
          {intent.model_version ? ` · model ${intent.model_version}` : " · rules only, no model"}
        </small>
      </p>
      {intent.review ? (
        <p>
          Reviewed: {intent.review.decision}
          {intent.review.corrected_primary ? ` as ${words(intent.review.corrected_primary)}` : ""}
          {intent.review.note ? ` · ${intent.review.note}` : ""}
        </p>
      ) : (
        <IntentReview messageId={messageId} observationId={intent.observation_id} />
      )}
    </section>
  );
}

export function OutboundItem({ entry: e }: { entry: OutboundEntry }) {
  return (
    <li aria-label="TEST outbound message">
      <p>
        <strong>TEST outbound</strong> · {karachiTime(e.at)} · template {e.template.name} ({e.template.language}, {e.template.category}) ·{" "}
        {e.state.replaceAll("_", " ")}
        {e.error_class ? ` · error: ${e.error_class}` : ""}
      </p>
      <p>Delivery: {deliveryText(e)}</p>
      {e.statuses.length > 0 ? (
        <ul aria-label="Signed webhook statuses">
          {e.statuses.map((s) => (
            <li key={`${s.status}-${s.at}`}>
              {s.status} at {karachiTime(s.at)}
              {s.error_code ? ` (error ${s.error_code})` : ""}
            </li>
          ))}
        </ul>
      ) : null}
    </li>
  );
}
