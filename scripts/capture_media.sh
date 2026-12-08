#!/bin/sh
# Re-create docs/portfolio/*.png and demo.gif from a fresh demo stack.
# WARNING: `docker compose down -v` deletes the local demo data (n8n, CRM, chat, ops) first.
# Chromium runs only inside the `capture` container and may only reach the demo services.
set -eu
cd "$(dirname "$0")/.."
OUT=docs/portfolio
mkdir -p "$OUT"
run_capture() {
  docker compose --profile media run --rm --no-deps --user "$(id -u):$(id -g)" -e HOME=/tmp \
    -v "$PWD/$OUT:/out" -v "$PWD/src/inboxcrm/web/static/fonts:/fonts:ro" \
    capture python capture.py "$1" /out
}
wait_for_cards() {
  for _ in $(seq 1 60); do
    n=$(docker compose exec -T db psql -U postgres -d ops -tAc \
      "SELECT count(*) FROM ops.messages WHERE status IN ('awaiting_approval', 'spam')")
    [ "$n" -ge "$1" ] && return 0
    sleep 2
  done
  echo "timed out waiting for $1 processed e-mails" >&2
  return 1
}

docker compose --profile media build capture
docker compose down -v
docker compose up -d --build --wait
docker compose run --rm demo seed-crm
docker compose run --rm demo send-fixtures --demo
wait_for_cards "$(docker compose run --rm --entrypoint python demo -c \
  'from inboxcrm.fixtures.emails import EMAILS; print(sum(e.demo for e in EMAILS))' | tr -d '\r')"
docker compose run --rm demo import-file data/contacts-demo.csv >/dev/null
# A dedupe dry run, then a real merge (the console screenshot shows the run with Undo).
docker compose exec -T ops python -c "
import os, httpx
h = {'X-Webhook-Token': os.environ['N8N_WEBHOOK_TOKEN']}
for mode in ('dry_run', 'apply'):
    httpx.post('http://n8n:5678/webhook/crm-dedupe', json={'mode': mode}, headers=h, timeout=60)
"
sleep 8
run_capture cover
run_capture gif
run_capture shots
ls -l "$OUT"
