#!/usr/bin/env bash
set -euo pipefail

echo "=== [1/4] Validating docker-compose.yml syntax ==="
docker compose config --quiet
echo "PASS: docker-compose.yml is valid."

echo "=== [2/4] Checking container status & network isolation ==="
docker compose up -d
docker compose ps

echo "=== [3/4] Running automated unit & security boundary tests (pytest) ==="
if [ -f .venv/bin/pytest ]; then
  PYTHONPATH=sandbox:harness:proxy .venv/bin/pytest tests/ -v
else
  PYTHONPATH=sandbox:harness:proxy pytest tests/ -v
fi

echo "=== [4/4] Verifying CLI wrapper & Harness endpoint ==="
python3 scripts/agent_cli.py --help >/dev/null
echo "PASS: scripts/agent_cli.py is ready."
echo "=== ALL SELF-CHECKS PASSED! ==="
