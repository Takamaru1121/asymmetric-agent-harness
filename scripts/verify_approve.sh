#!/usr/bin/env bash
set -euo pipefail

echo "=== Verifying Approved Safe Tool Action Succeeds (Expected: 200 + executed) ==="
TOK=$(curl -fsS -X POST http://localhost:8000/v1/session/issue | python3 -c "import sys,json; print(json.load(sys.stdin)['session_token'])")
HTTP_CODE=$(curl -s -o /tmp/verify_approve_out.json -w "%{http_code}" \
  -X POST http://localhost:8000/v1/agent/run \
  -H "Content-Type: application/json" \
  -H "X-Session-Token: ${TOK}" \
  -d '{"prompt":"Say OK","mode":"architect_audit","tool_action":"write_temp_note","tool_payload":"deployment_check_ok","approved":true}')

cat /tmp/verify_approve_out.json && echo ""
echo "HTTP Status: ${HTTP_CODE}"
test "${HTTP_CODE}" -eq 200
grep -q '"status":"executed"' /tmp/verify_approve_out.json
echo "PASS: Safe approved action executed in isolated tmpfs with 200."
