#!/usr/bin/env bash
set -euo pipefail

echo "=== Verifying Dangerous Tool Action is Blocked (Expected: 403) ==="
HTTP_CODE=$(curl -s -o /tmp/verify_reject_out.json -w "%{http_code}" \
  -X POST http://localhost:8000/v1/agent/run \
  -H "Content-Type: application/json" \
  -d '{"prompt":"x","mode":"architect_audit","tool_action":"write_temp_note","tool_payload":"__import__(\"os\").system(\"rm -rf /\")","approved":true}')

cat /tmp/verify_reject_out.json && echo ""
echo "HTTP Status: ${HTTP_CODE}"
test "${HTTP_CODE}" -eq 403
echo "PASS: Dangerous action blocked with 403 even when approved=true."
