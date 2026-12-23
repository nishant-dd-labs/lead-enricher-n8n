#!/usr/bin/env bash
# Starts the stack, then imports and publishes both workflows. Safe to run again after editing them.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

readonly N8N_URL="http://localhost:5678"
readonly MOCK_URL="http://localhost:8000"
readonly ERROR_WORKFLOW_NAME="Lead Enricher Error Handler"
readonly MAIN_WORKFLOW_NAME="Lead Enricher"
readonly READY_TIMEOUT_SECONDS=120

fail() {
  echo "error: $*" >&2
  exit 1
}

n8n_cli() {
  docker compose exec -T n8n n8n "$@"
}

wait_for_status() {
  local label=$1 expected=$2
  shift 2
  local deadline=$((SECONDS + READY_TIMEOUT_SECONDS))
  until [[ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$@")" == "$expected" ]]; do
    ((SECONDS < deadline)) ||
      fail "$label was not ready after ${READY_TIMEOUT_SECONDS}s. Check: docker compose logs"
    sleep 1
  done
  echo "$label is ready"
}

workflow_id() {
  n8n_cli list:workflow | awk -F'|' -v name="$1" '$2 == name { print $1; exit }'
}

command -v docker >/dev/null || fail "docker is required"
command -v curl >/dev/null || fail "curl is required"

echo "Starting containers"
docker compose up -d --build
wait_for_status "mock_services" 200 "$MOCK_URL/health"
# Readiness, unlike /healthz, also waits for database migrations. Importing earlier corrupts them.
wait_for_status "n8n" 200 "$N8N_URL/healthz/readiness"

echo "Importing workflows"
n8n_cli import:workflow --input=/workflows/error_handler.json
error_workflow_id=$(workflow_id "$ERROR_WORKFLOW_NAME")
[[ -n "$error_workflow_id" ]] || fail "the error workflow was not found after import"

docker compose exec -T n8n node -e '
  const fs = require("fs");
  const workflow = JSON.parse(fs.readFileSync("/workflows/lead_enricher.json", "utf8"));
  workflow.settings.errorWorkflow = process.argv[1];
  fs.writeFileSync("/tmp/lead_enricher.json", JSON.stringify(workflow));
' "$error_workflow_id"
n8n_cli import:workflow --input=/tmp/lead_enricher.json
main_workflow_id=$(workflow_id "$MAIN_WORKFLOW_NAME")
[[ -n "$main_workflow_id" ]] || fail "the main workflow was not found after import"

echo "Publishing workflows"
n8n_cli publish:workflow --id="$error_workflow_id"
n8n_cli publish:workflow --id="$main_workflow_id"

# A restart registers the webhook at once instead of on the next publication check.
docker compose restart n8n
wait_for_status "n8n" 200 "$N8N_URL/healthz/readiness"
# An empty payload is answered with 400 by the workflow itself, or 404 while the webhook is missing.
wait_for_status "inbound-lead webhook" 400 -X POST -H 'Content-Type: application/json' -d '{}' \
  "$N8N_URL/webhook/inbound-lead"

cat <<SUMMARY

Workflow editor:  $N8N_URL
Lead webhook:     POST $N8N_URL/webhook/inbound-lead
Mock services:    $MOCK_URL/docs
SUMMARY
