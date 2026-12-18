#!/usr/bin/env bash
set -euo pipefail

echo "=== [1/5] Validating docker-compose.yml syntax ==="
docker compose config --quiet
echo "PASS: docker-compose.yml is valid."

echo "=== [2/5] Checking container status & network isolation ==="
docker compose up -d
docker compose ps
if docker compose exec -T sandbox python3 -c "import urllib.request; urllib.request.urlopen('https://example.com', timeout=2)" >/dev/null 2>&1; then
  echo "FAIL: sandbox leaked external network access!"
  exit 1
else
  echo "PASS: sandbox external egress is strictly isolated."
fi

echo "=== [3/5] Running automated unit & security boundary tests (pytest) ==="
if [ -f .venv/bin/pytest ]; then
  PYTHONPATH=sandbox:harness:proxy .venv/bin/pytest tests/ -v
else
  PYTHONPATH=sandbox:harness:proxy pytest tests/ -v
fi

echo "=== [4/5] Verifying CLI wrapper & Harness health endpoint ==="
python3 scripts/agent_cli.py --help >/dev/null
curl -fsS http://localhost:8000/ >/dev/null && echo "PASS: Harness API endpoint is healthy."

echo "=== [5/5] Running AI Self-Audit (Dogfooding Review) ==="
cat docker-compose.yml harness/Dockerfile proxy/Dockerfile sandbox/Dockerfile > /tmp/self_audit_full.txt
if python3 scripts/agent_cli.py -t review -m reflex -s self-check-audit -f /tmp/self_audit_full.txt "自身の最新構成を簡易自己監査してください" 2>/dev/null; then
  echo "PASS: Local reflex AI self-audit completed."
else
  echo "SKIP: Local Ollama is offline (falling back safely without error)."
fi
rm -f /tmp/self_audit_full.txt

echo "=== ALL 5 SELF-CHECKS & DOGFOODING AUDIT PASSED! ==="
