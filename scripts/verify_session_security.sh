#!/usr/bin/env bash
set -euo pipefail

BASE_URL="http://localhost:8000"

echo "=== [1/5] Client-supplied session_id rejection (Expected: 401) ==="
CODE_SPOOF=$(curl -s -o /dev/null -w "%{http_code}" -X POST "${BASE_URL}/v1/agent/run" \
  -H "Content-Type: application/json" \
  -d '{"prompt":"hi","mode":"architect_audit","session_id":"attacker-chosen-id"}')
echo "Status: ${CODE_SPOOF}"
test "${CODE_SPOOF}" -eq 401

echo "=== [2/5] Forged X-Session-Token rejection (Expected: 401) ==="
CODE_FORGE=$(curl -s -o /dev/null -w "%{http_code}" -X POST "${BASE_URL}/v1/agent/run" \
  -H "Content-Type: application/json" \
  -H "X-Session-Token: sess-000000000000000000000000.invalid_signature_000000" \
  -d '{"prompt":"hi","mode":"architect_audit"}')
echo "Status: ${CODE_FORGE}"
test "${CODE_FORGE}" -eq 401

echo "=== [3/5] Anonymous tool execution rejection (Expected: 403) ==="
CODE_ANON=$(curl -s -o /dev/null -w "%{http_code}" -X POST "${BASE_URL}/v1/agent/run" \
  -H "Content-Type: application/json" \
  -d '{"prompt":"x","mode":"architect_audit","tool_action":"safe_calc","tool_payload":"1+1","approved":true}')
echo "Status: ${CODE_ANON}"
test "${CODE_ANON}" -eq 403

echo "=== [4/5] Session issue rate limit (10x 200 -> 11th 429) & IDE Bearer auth (200) ==="
python3 - << 'PY'
import json, urllib.request, urllib.error

codes = []
last_tok = ""
for _ in range(11):
    try:
        res = urllib.request.urlopen(urllib.request.Request("http://localhost:8000/v1/session/issue", method="POST"))
        codes.append(res.status)
        last_tok = json.loads(res.read().decode())["session_token"]
    except urllib.error.HTTPError as e:
        codes.append(e.code)

print("Issue statuses:", codes)
assert codes.count(200) == 10 and codes[-1] == 429

req = urllib.request.Request(
    "http://localhost:8000/v1/chat/completions",
    data=json.dumps({"model": "harness-architect", "messages": [{"role": "user", "content": "Say OK"}]}).encode(),
    headers={"Content-Type": "application/json", "Authorization": f"Bearer {last_tok}"}
)
res_oai = urllib.request.urlopen(req)
print("IDE Bridge Bearer status:", res_oai.status)
assert res_oai.status == 200
PY

echo "=== [5/5] Post-tool LLM failure returns degraded=true with sanitized message (Expected: 200) ==="
docker compose restart harness >/dev/null
sleep 2
TOK=$(curl -fsS -X POST "${BASE_URL}/v1/session/issue" | python3 -c "import sys,json; print(json.load(sys.stdin)['session_token'])")
OUT=$(curl -fsS -X POST "${BASE_URL}/v1/agent/run" \
  -H "Content-Type: application/json" \
  -H "X-Session-Token: ${TOK}" \
  -d '{"prompt":"x","mode":"reflex","tool_action":"write_temp_note","tool_payload":"degraded_test_ok","approved":true}')
echo "${OUT}"
echo "${OUT}" | grep -q '"degraded":true'
echo "${OUT}" | grep -q '"status":"executed"'
! echo "${OUT}" | grep -q 'host.docker.internal'
echo "PASS: All 5 session security & idempotency checks verified!"
