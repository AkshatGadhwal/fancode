#!/usr/bin/env bash
# End-to-end check in a throwaway Compose project. Never touches the demo stack or its data.
set -euo pipefail
cd "$(dirname "$0")/.."

export COMPOSE_PROJECT_NAME=fancode-verify
export AGGREGATOR_PORT="${VERIFY_PORT:-18000}" PROVIDER_B_PORT="${VERIFY_PROVIDER_B_PORT:-18001}"
export MOCK_B_AUTO_ADVANCE_SECONDS=0 POLL_INTERVAL_SECONDS=0.3
export PRIMARY_PROVIDER=provider-a

cleanup() { docker compose --profile tools down -v --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup

docker compose up -d --build --wait --quiet-pull
docker compose run --rm verify

read_all() {
  for path in /matches /matches/match-1001 /matches/match-1001/score /matches/match-1001/commentary; do
    curl -fsS "http://127.0.0.1:${AGGREGATOR_PORT}${path}"; echo
  done
}

echo "Restart: kill the aggregator, start it on the same database"
before="$(read_all)"
docker compose kill aggregator >/dev/null 2>&1
docker compose up -d --wait aggregator >/dev/null 2>&1
if [ "$before" = "$(read_all)" ]; then
  echo "  ok   every read endpoint returns the same data"
else
  echo "  FAIL read endpoints changed after the restart"; exit 1
fi

echo "Database down: writes get a retryable 5xx, then recover"
docker compose stop db >/dev/null 2>&1
code="$(curl -s -o /dev/null -m 30 -w '%{http_code}' -H 'content-type: application/json' \
  -d '{"provider":"provider-a","deliveryId":"v1","providerMatchId":"a-match-1001","snapshot":{"sequence":900,"revision":1,"status":"live","innings":1,"runs":99,"wickets":1,"overs":"9.9"}}' \
  "http://127.0.0.1:${AGGREGATOR_PORT}/webhooks/provider-a" || true)"
[ "$code" = 503 ] && echo "  ok   503 while the database is down" || { echo "  FAIL got $code"; exit 1; }
docker compose up -d --wait db >/dev/null 2>&1
docker compose run --rm --no-deps --entrypoint python verify -c '
import asyncio, httpx
from mocks.provider_a import deliver, event, snapshot
async def main():
    async with httpx.AsyncClient() as client:
        body = event("d900", snapshot(900, 1, "99/1", "9.9"))
        assert (await deliver(client, "http://aggregator:8000/webhooks/provider-a", body)).is_success
asyncio.run(main())'
curl -fsS "http://127.0.0.1:${AGGREGATOR_PORT}/matches/match-1001/score" | grep -q '"runs":99' \
  && echo "  ok   the retry is accepted once the database is back" || { echo "  FAIL"; exit 1; }
echo "verify.sh: everything passed"
