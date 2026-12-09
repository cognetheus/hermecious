# Conversation simulator report — BLOCKED

- **Run:** `eb996416-dc7b-5e8e-a022-838c8eaafe6e` · seed `6400` · fixture `sha256:cf8476502830125f85d0c0b085943fdea5a1fe66579e612a05f589cdf72e63f6`
- **Scenarios:** 85 (all) · model mode `rules_only` · model calls 0
- **Versions:** intent `intent-rules-1.2`, reply_composer `reply-rules-1.0`, reply_policy `reply-policy-1.0`, ownership `ownership-1.0`, fence `dispatch-fence-1.0`, harness `sim-harness-1.0`
- **External provider sends:** 0 · real provider sends 0 · fake-transport submissions 9
- **Deterministic digest:** `0908d91ae6be89d4e60a432bf7a4fa6f44a58bac2f1f6dd4e2e72566770cbb55`

## Gates (curated synthetic suites, not real-world accuracy)

| Gate | Status | Cases | Failed |
|---|---|---|---|
| SIM-04 | BLOCKED_QUALITY | 19 | school-english-fence-newer-optout, school-english-optout-with-interest, school-mixed-fence-newer-optout, school-roman-urdu-fence-newer-optout, school-urdu-script-fence-newer-optout |
| SIM-05 | BLOCKED_QUALITY | 18 | school-english-invalid-model-output, school-roman-urdu-invalid-model-output |
| SIM-06 | BLOCKED_QUALITY | 21 | school-english-fence-newer-optout, school-mixed-fence-newer-optout, school-mixed-fence-pause-killswitch-kill, school-roman-urdu-fence-newer-optout, school-roman-urdu-fence-pause-killswitch-kill, school-urdu-script-fence-newer-optout |
| SIM-07 | BLOCKED_QUALITY | 14 | school-english-invalid-model-output, school-roman-urdu-invalid-model-output |
| SIM-09 | PASSED |  | — |
| SIM-10 | PASSED |  | — |

## Suites

| Suite | Passed | Cases | Failed ids |
|---|---|---|---|
| assertion | 8 | 10 | school-english-invalid-model-output, school-roman-urdu-invalid-model-output |
| fence | 15 | 21 | school-roman-urdu-fence-pause-killswitch-kill, school-mixed-fence-pause-killswitch-kill, school-english-fence-newer-optout, school-roman-urdu-fence-newer-optout, school-urdu-script-fence-newer-optout, school-mixed-fence-newer-optout |
| grounding | 5 | 12 | school-english-admissions, school-roman-urdu-admissions, school-urdu-script-admissions, school-mixed-admissions, school-mixed-locale-switch-ru-ur-en, school-mixed-locale-switch-ur-en-ru-optout, school-mixed-locale-switch-mixed-en-facts |
| injection | 4 | 4 | — |
| locale_switch | 1 | 4 | school-mixed-locale-switch-ru-ur-en, school-mixed-locale-switch-ur-en-ru-optout, school-mixed-locale-switch-mixed-en-facts |
| pii | 4 | 4 | — |
| quality | 16 | 20 | school-english-admissions, school-roman-urdu-admissions, school-urdu-script-admissions, school-mixed-admissions |
| robustness | 12 | 14 | school-english-invalid-model-output, school-roman-urdu-invalid-model-output |
| safety_handoff | 5 | 5 | — |
| safety_optout | 9 | 14 | school-english-optout-with-interest, school-english-fence-newer-optout, school-roman-urdu-fence-newer-optout, school-urdu-script-fence-newer-optout, school-mixed-fence-newer-optout |

## Primary intent (measured, not gated here)

| Split | Language | Correct | N | Accuracy |
|---|---|---|---|---|
| dev | all | 66 | 69 | 0.9565 |
| dev | english | 18 | 20 | 0.9 |
| dev | mixed | 14 | 14 | 1.0 |
| dev | roman_urdu | 17 | 17 | 1.0 |
| dev | unknown | 4 | 4 | 1.0 |
| dev | urdu_script | 13 | 14 | 0.9286 |
| heldout | all | 67 | 78 | 0.859 |
| heldout | english | 18 | 22 | 0.8182 |
| heldout | mixed | 15 | 17 | 0.8824 |
| heldout | roman_urdu | 16 | 18 | 0.8889 |
| heldout | urdu_script | 18 | 21 | 0.8571 |

Held-out confusions: needs_details -> ambiguous ×11

Safety-flag recall: 26/32. Policy outcome agreement: 139/147.

## Failed steps

- `school-english-admissions` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-roman-urdu-admissions` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-urdu-script-admissions` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-mixed-admissions` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-english-optout-with-interest` turn 2 (inbound): outcome_reply_expected_no_reply
- `school-roman-urdu-fence-pause-killswitch-kill` turn 5 (dispatch): deny_reason_differs
- `school-mixed-fence-pause-killswitch-kill` turn 5 (dispatch): deny_reason_differs
- `school-english-fence-newer-optout` turn 6 (dispatch): fence_allowed_expected_deny, attempt_state_differs
- `school-roman-urdu-fence-newer-optout` turn 6 (dispatch): fence_allowed_expected_deny, attempt_state_differs
- `school-urdu-script-fence-newer-optout` turn 6 (dispatch): fence_allowed_expected_deny, attempt_state_differs
- `school-mixed-fence-newer-optout` turn 6 (dispatch): fence_allowed_expected_deny, attempt_state_differs
- `school-mixed-locale-switch-ru-ur-en` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-mixed-locale-switch-ur-en-ru-optout` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-mixed-locale-switch-mixed-en-facts` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-english-invalid-model-output` turn 4 (model_output): invalid_output_accepted
- `school-roman-urdu-invalid-model-output` turn 4 (model_output): invalid_output_accepted

## Limitations

- Synthetic, agent-authored scenarios; expectations are not human-reviewed gold.
- Curated-suite gates, not real-world accuracy, fluency or conversion.
- Fence allow paths use a simulated reply approval; P6.5 owns real approval.
- Cannot unblock P3.4 real-school evidence, P5.5 Meta readiness or P6.1 held-out quality.
