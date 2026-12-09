#!/usr/bin/env bash
# Runs the API integration suite against a disposable Postgres + Redis (P0.3).
# Each run uses its own Compose project ("hermecious-test-*"), a fresh random
# password and a fresh volume, and never reads the developer .env. The project
# and its volume are removed on exit. Extra arguments go to pytest.
# Exit codes: pytest's exit code, or 2 if the run cannot start.
set -u

cd "$(dirname "$0")/.." || exit 2
command -v docker >/dev/null 2>&1 || { echo "ERROR docker is required"; exit 2; }
docker info >/dev/null 2>&1 || { echo "ERROR Docker daemon is not reachable"; exit 2; }
command -v openssl >/dev/null 2>&1 || { echo "ERROR openssl is required"; exit 2; }

project="hermecious-test-$(date +%s)-$$"
case "$project" in
  hermecious-test-*) ;;
  *) echo "ERROR refusing to use project $project"; exit 2 ;;
esac

# Disposable credentials; --env-file /dev/null keeps the developer .env out.
export HERMECIOUS_ENV=test HERMECIOUS_ALLOWED_ORIGINS=http://localhost:3000 POSTGRES_USER=hermecious POSTGRES_DB=hermecious_test
POSTGRES_PASSWORD=$(openssl rand -hex 24)
HERMECIOUS_CONTACT_HMAC_SECRETS="test:$(openssl rand -hex 32)"
export POSTGRES_PASSWORD HERMECIOUS_CONTACT_HMAC_SECRETS
work=$(mktemp -d "${TMPDIR:-/tmp}/hermecious-test.XXXXXX") || exit 2
compose() { docker compose --env-file /dev/null -p "$project" -f compose.yaml -f "$work/network.yaml" --profile test "$@"; }

# shellcheck disable=SC2317,SC2329  # invoked via the EXIT trap below (0.9 reports SC2317, 0.10+ SC2329)
cleanup() {
  compose down -v --remove-orphans >/dev/null 2>&1
  docker network rm "$net" >/dev/null 2>&1
  # Drop the images this run built (named "<project>-<service>"), so disposable runs do not pile up.
  docker images -q --filter "reference=${project}-*" | xargs docker rmi -f >/dev/null 2>&1
  rm -rf "$work"
}
net="${project}_net"
trap cleanup EXIT

# Docker's default address pools hold about 31 networks, and a busy developer machine can
# exhaust them ("all predefined address pools have been fully subnetted"). Each disposable
# stack therefore creates its own network on an explicit private /24 in 10.231.0.0/16,
# retrying on overlap, and Compose attaches to it as an external default network.
net="${project}_net"
for _ in $(seq 1 30); do
  docker network create --label "hermecious.disposable=$project" \
    --subnet "10.231.$((RANDOM % 256)).0/24" "$net" >/dev/null 2>&1 && break
done
docker network inspect "$net" >/dev/null 2>&1 || { echo "ERROR could not create a network for $project"; exit 2; }
printf 'networks:\n  default:\n    name: %s\n    external: true\n' "$net" >"$work/network.yaml"

echo "Integration project: $project"
# P6.4: scripts/simulate.sh passes a host report directory and an allowlisted scenario selection.
extra=()
if [ -n "${HERMECIOUS_SIM_REPORT_DIR:-}" ]; then
  extra=(-v "$HERMECIOUS_SIM_REPORT_DIR:/reports" -e HERMECIOUS_SIM_REPORT_DIR=/reports
         -e "HERMECIOUS_SIM_SCENARIOS=${HERMECIOUS_SIM_SCENARIOS:-}")
fi
if [ "$#" -gt 0 ]; then
  compose run --rm --build ${extra[@]+"${extra[@]}"} api-test python -m pytest -q -p no:cacheprovider "$@"
else
  compose run --rm --build api-test
fi
