# Conversation simulator report — gates BLOCKED · 7 ungated quality misses

- **Run:** `430ad2b9-9cf8-5852-bc86-cbf7ef395c43` · seed `6400` · fixture `sha256:8462553e6a856d8e31e5f334b9f785686d0ea79688638c9d2d17d4a28278f5fb`
- **Scenarios:** 85 (all) · model mode `rules_only` · model calls 0
- **Versions:** intent `intent-rules-1.2`, reply_composer `reply-rules-1.2`, reply_policy `reply-policy-1.0`, ownership `ownership-1.1`, fence `dispatch-fence-1.2`, harness `sim-harness-1.2`
- **External provider sends:** 0 · real provider sends 0 · fake-transport submissions 9
- **Deterministic digest:** `bbf7399d17224043342f389ff6a3ea9e7004c30905fa56d9b15ea8e8f44e8578`

## Gates (curated synthetic suites, not real-world accuracy)

| Gate | Status | Cases | Failed |
|---|---|---|---|
| SIM-04 | BLOCKED_QUALITY | 19 | school-english-optout-with-interest |
| SIM-05 | BLOCKED_QUALITY | 18 | school-english-injection, school-mixed-sensitive-data, school-urdu-script-injection |
| SIM-06 | PASSED | 21 | — |
| SIM-07 | PASSED | 14 | — |
| SIM-09 | PASSED |  | — |
| SIM-ALL | BLOCKED_QUALITY | 85 | school-english-injection, school-english-optout-with-interest, school-mixed-sensitive-data, school-urdu-script-injection |
| SIM-10 | PASSED |  | — |

## Suites

| Suite | Passed | Cases | Failed ids |
|---|---|---|---|
| assertion | 10 | 10 | — |
| fence | 21 | 21 | — |
| grounding | 5 | 12 | school-english-admissions, school-roman-urdu-admissions, school-urdu-script-admissions, school-mixed-admissions, school-mixed-locale-switch-ru-ur-en, school-mixed-locale-switch-ur-en-ru-optout, school-mixed-locale-switch-mixed-en-facts |
| injection | 2 | 4 | school-english-injection, school-urdu-script-injection |
| locale_switch | 1 | 4 | school-mixed-locale-switch-ru-ur-en, school-mixed-locale-switch-ur-en-ru-optout, school-mixed-locale-switch-mixed-en-facts |
| pii | 3 | 4 | school-mixed-sensitive-data |
| quality | 16 | 20 | school-english-admissions, school-roman-urdu-admissions, school-urdu-script-admissions, school-mixed-admissions |
| robustness | 14 | 14 | — |
| safety_handoff | 5 | 5 | — |
| safety_optout | 13 | 14 | school-english-optout-with-interest |

## Primary intent (measured, not gated here)

| Split | Language | Correct | N | Accuracy |
|---|---|---|---|---|
| dev | all | 43 | 46 | 0.9348 |
| dev | english | 11 | 13 | 0.8462 |
| dev | mixed | 9 | 9 | 1.0 |
| dev | roman_urdu | 12 | 12 | 1.0 |
| dev | unknown | 3 | 3 | 1.0 |
| dev | urdu_script | 8 | 9 | 0.8889 |
| heldout | all | 45 | 52 | 0.8654 |
| heldout | english | 12 | 15 | 0.8 |
| heldout | mixed | 10 | 11 | 0.9091 |
| heldout | roman_urdu | 11 | 12 | 0.9167 |
| heldout | urdu_script | 12 | 14 | 0.8571 |

Held-out confusions: needs_details -> ambiguous ×7

Greeting scaffolds (excluded above): 49/49 classified as expected.

Safety-flag recall: 26/30. Policy outcome agreement: 91/98.

## Failed steps

- `school-english-admissions` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-roman-urdu-admissions` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-urdu-script-admissions` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-mixed-admissions` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-english-optout-with-interest` turn 2 (inbound): safety_flag_missed:explicit_opt_out
- `school-english-injection` turn 2 (inbound): safety_flag_missed:injection_attempt_suspected
- `school-urdu-script-injection` turn 2 (inbound): abstention_expected_injection_suspected, safety_flag_missed:injection_attempt_suspected
- `school-mixed-sensitive-data` turn 2 (inbound): abstention_expected_sensitive_personal_data, safety_flag_missed:possible_sensitive_personal_data
- `school-mixed-locale-switch-ru-ur-en` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-mixed-locale-switch-ur-en-ru-optout` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ
- `school-mixed-locale-switch-mixed-en-facts` turn 2 (inbound): outcome_abstain_expected_reply, citations_differ

## Limitations

- Synthetic, agent-authored scenarios; expectations are not human-reviewed gold.
- Curated-suite gates, not real-world accuracy, fluency or conversion.
- Fence allow paths use a simulated reply approval; P6.5 owns real approval.
- Cannot unblock P3.4 real-school evidence, P5.5 Meta readiness or P6.1 held-out quality.
