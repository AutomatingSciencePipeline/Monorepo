#!/bin/bash
# Manual outage test for the agent audit log (agentic plan §8.3, invariant S-8).
#
# Scales MongoDB to zero on the DEV cluster, checks that every state-changing agent route refuses
# with 503 degraded while the audit log is down, scales MongoDB back up, and checks that a
# degraded_mode record covering the outage was written once it recovered.
#
# Run it against the dev cluster only: GLADOS is unavailable to everyone while MongoDB is down.
#
# Requires: kubectl pointed at the dev cluster, curl, jq.
# Environment:
#   GLADOS_URL     Base URL of the dev GLADOS frontend, e.g. https://glados-dev.example.edu
#   GLADOS_TOKEN   A CLI token for a test account (the token the MCP facade would send)
#   MONGO_STATEFULSET    StatefulSet name (default: glados-mongodb)
#   MONGO_REPLICAS       Replicas to restore (default: 3)
#   MONGO_AUTH_SECRET    Secret with the root password (default: glados-mongodb-auth)
#   MONGO_ROOT_USER      Root user name (default: adminuser)
set -euo pipefail

: "${GLADOS_URL:?Set GLADOS_URL to the dev frontend URL}"
: "${GLADOS_TOKEN:?Set GLADOS_TOKEN to a CLI token for a test account}"
STATEFULSET="${MONGO_STATEFULSET:-glados-mongodb}"
REPLICAS="${MONGO_REPLICAS:-3}"
AUTH_SECRET="${MONGO_AUTH_SECRET:-glados-mongodb-auth}"
ROOT_USER="${MONGO_ROOT_USER:-adminuser}"
AGENT_MARKER="glados-mcp"
# A well-formed id that does not need to exist: while MongoDB is down nothing gets that far
FAKE_EXP_ID="000000000000000000000000"

for tool in kubectl curl jq; do
  command -v "$tool" >/dev/null || { echo "Missing required tool: $tool"; exit 1; }
done

echo "kubectl context: $(kubectl config current-context)"
read -r -p "This takes MongoDB down on that cluster. Type 'dev' to continue: " confirm
[ "$confirm" = "dev" ] || { echo "Aborted."; exit 1; }

failures=0
pass() { echo "  PASS: $1"; }
fail() { echo "  FAIL: $1"; failures=$((failures + 1)); }

mongo_eval() {
  local password
  password="$(kubectl get secret "$AUTH_SECRET" -o jsonpath='{.data.mongodb-root-password}' | base64 -d)"
  kubectl exec "${STATEFULSET}-0" -- mongosh --quiet -u "$ROOT_USER" -p "$password" \
    --authenticationDatabase admin "mongodb://localhost:27017/gladosdb" --eval "$1"
}

# Prints "<status> <body>" for a JSON POST
post_json() {
  local route="$1" body="$2" response status
  response="$(curl -sS --max-time 60 -w '\n%{http_code}' -H 'Content-Type: application/json' \
    -d "$body" "$GLADOS_URL$route" || true)"
  status="${response##*$'\n'}"
  echo "$status ${response%$'\n'*}"
}

expect_degraded() {
  local label="$1" result="$2"
  local status="${result%% *}" body="${result#* }"
  if [ "$status" = "503" ] && [ "$(echo "$body" | jq -r '.error' 2>/dev/null)" = "degraded" ]; then
    pass "$label refused with 503 degraded"
  else
    fail "$label returned $status $body (expected 503 degraded)"
  fi
}

test_started="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "Test started at $test_started"

echo "1. Audit log is healthy before the outage"
result="$(post_json /api/cli/auditHealth "$(jq -nc --arg t "$GLADOS_TOKEN" '{token: $t}')")"
[ "${result%% *}" = "200" ] && pass "auditHealth is healthy" || fail "auditHealth returned $result before the outage"

echo "2. Scaling $STATEFULSET to 0"
kubectl scale statefulset "$STATEFULSET" --replicas=0
kubectl wait --for=delete pod -l "app.kubernetes.io/instance=$STATEFULSET" --timeout=300s || true

echo "3. State-changing agent requests are refused while MongoDB is down"
result="$(post_json /api/cli/auditHealth "$(jq -nc --arg t "$GLADOS_TOKEN" '{token: $t}')")"
if [ "${result%% *}" = "503" ] && [ "$(echo "${result#* }" | jq -r '.healthy' 2>/dev/null)" = "false" ]; then
  pass "auditHealth reports unhealthy"
else
  fail "auditHealth returned $result during the outage (expected 503 healthy:false)"
fi

expect_degraded "cancelExp" "$(post_json /api/cli/cancelExp \
  "$(jq -nc --arg t "$GLADOS_TOKEN" --arg e "$FAKE_EXP_ID" --arg a "$AGENT_MARKER" '{token: $t, eid: $e, agent: $a}')")"
expect_degraded "start" "$(post_json "/api/experiments/start/$FAKE_EXP_ID" \
  "$(jq -nc --arg t "$GLADOS_TOKEN" --arg a "$AGENT_MARKER" '{token: $t, agent: $a}')")"

tmp_file="$(mktemp)"
echo "print('outage test')" > "$tmp_file"
response="$(curl -sS --max-time 60 -w '\n%{http_code}' -F "userToken=$GLADOS_TOKEN" -F "agent=$AGENT_MARKER" \
  -F "file=@$tmp_file;filename=outage_test.py" "$GLADOS_URL/api/cli/uploadFile" || true)"
expect_degraded "uploadFile" "${response##*$'\n'} ${response%$'\n'*}"
printf 'name: outage test\n' > "$tmp_file"
response="$(curl -sS --max-time 60 -w '\n%{http_code}' -F "userToken=$GLADOS_TOKEN" -F "agent=$AGENT_MARKER" \
  -F "execFileID=$FAKE_EXP_ID" -F "file=@$tmp_file;filename=experiment.yaml" "$GLADOS_URL/api/cli/submitExp" || true)"
expect_degraded "submitExp" "${response##*$'\n'} ${response%$'\n'*}"
rm -f "$tmp_file"

echo "4. Scaling $STATEFULSET back to $REPLICAS"
kubectl scale statefulset "$STATEFULSET" --replicas="$REPLICAS"
kubectl rollout status statefulset "$STATEFULSET" --timeout=600s

echo "5. Waiting for the audit log to report healthy (this writes the degraded_mode record)"
healthy=false
for _ in $(seq 1 30); do
  result="$(post_json /api/cli/auditHealth "$(jq -nc --arg t "$GLADOS_TOKEN" '{token: $t}')")"
  if [ "${result%% *}" = "200" ]; then healthy=true; break; fi
  sleep 10
done
[ "$healthy" = true ] && pass "auditHealth is healthy again" || fail "auditHealth did not recover within 5 minutes"

echo "6. A degraded_mode record covers the outage"
gaps="$(mongo_eval "db.agent_audit.countDocuments({action_type: 'degraded_mode', timestamp: {\$gte: new Date('$test_started')}})" | tail -n 1)"
if [ "${gaps:-0}" -ge 1 ] 2>/dev/null; then
  pass "$gaps degraded_mode record(s) written since $test_started"
  mongo_eval "db.agent_audit.find({action_type: 'degraded_mode', timestamp: {\$gte: new Date('$test_started')}}, {_id: 0, degraded_from: 1, degraded_until: 1, failed_writes: 1}).toArray()"
else
  fail "no degraded_mode record found since $test_started (got: ${gaps:-nothing})"
fi

echo
if [ "$failures" -eq 0 ]; then
  echo "All checks passed."
else
  echo "$failures check(s) failed."
  exit 1
fi
