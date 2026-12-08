#!/usr/bin/env bash
# Bring up the Docker Compose stack and run the 56-check HTTP acceptance
# scenario against it. The stack is left running so you can open /docs.
#
# Usage: bash scripts/verify_compose.sh [--down-after]
set -euo pipefail
cd "$(dirname "$0")/.."

DOWN_AFTER=0
if [ "${1:-}" = "--down-after" ]; then DOWN_AFTER=1; fi

echo "==> docker compose build + up"
docker compose up -d --build

echo "==> waiting for drill health at http://localhost:8000/healthz"
for i in $(seq 1 90); do
  if curl -fsS --max-time 3 http://localhost:8000/healthz >/dev/null 2>&1; then
    echo "drill is healthy"; break
  fi
  if [ "$i" -eq 90 ]; then
    echo "drill did not become healthy; recent logs:" >&2
    docker compose logs --tail=80 drill origin >&2 || true
    exit 1
  fi
  sleep 2
done

mkdir -p verify_tmp
set +e
python3 tools/http_scenario.py \
  --base-url http://localhost:8000 \
  --origin-url http://localhost:8081 \
  --media-dir ./media \
  --report verify_tmp/compose_report.json
RC=$?

echo
echo "==> two-tier cache acceptance (small memory budget, disk spill, write failure, reset)"
python3 tools/cache_scenario.py \
  --base-url http://localhost:8000 \
  --origin-url http://localhost:8081 \
  --media-dir ./media \
  --memory-limit 700000 \
  --report verify_tmp/compose_cache_report.json
CACHE_RC=$?
set -e

echo
echo "==> compose services:"
docker compose ps || true
echo "==> drill/origin logs (last 40 lines each):"
docker compose logs --tail=40 drill origin || true

if [ "$DOWN_AFTER" -eq 1 ]; then
  echo "==> tearing down"
  docker compose down -v || true
fi

if [ "$RC" -ne 0 ] || [ "$CACHE_RC" -ne 0 ]; then
  echo "acceptance RC=$RC cache RC=$CACHE_RC" >&2
  exit 1
fi
exit 0
