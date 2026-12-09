#!/usr/bin/env bash
# P6.4 conversation simulator (ADR-034). Runs synthetic scenarios through the real P5.2 to P6.3 code in a
# disposable Postgres + Redis stack (scripts/test-integration.sh), with a fake transport and all external
# network refused. Writes report.json and report.md to apps/api/sim-reports/ (git-ignored).
#
# Usage: bash scripts/simulate.sh [scenario_id|cluster ...]
#   bash scripts/simulate.sh school-roman-urdu-admissions
#   bash scripts/simulate.sh explicit-optout fence-takeover-queued
#   bash scripts/simulate.sh             # every scenario
# Only ids and clusters from apps/api/tests/fixtures/conversations/scenarios_v2.jsonl are accepted.
# A stale report is removed first, so a failed or not-started run never prints the previous run's results.
set -u

cd "$(dirname "$0")/.." || exit 2
for arg in "$@"; do
  case "$arg" in
    *[!a-z0-9-]*|"") echo "ERROR not a scenario id or cluster: $arg"; exit 2 ;;
  esac
done
selection=$(IFS=,; echo "$*")
out="apps/api/sim-reports"
mkdir -p "$out" && chmod 777 "$out"
rm -f "$out/report.json" "$out/report.md"
HERMECIOUS_SIM_SCENARIOS="$selection" HERMECIOUS_SIM_REPORT_DIR="$PWD/$out" \
  bash scripts/test-integration.sh tests/integration/test_conversation_simulator.py::test_sim_run -q -rf
status=$?
if [ -f "$out/report.md" ]; then
  cat "$out/report.md"
  echo "Reports: $out/report.json, $out/report.md (exit $status)"
else
  echo "ERROR no report was written (exit $status)"
  [ "$status" -ne 0 ] || status=1
fi
exit "$status"
