#!/bin/sh
# n8n with a reproducible first start: owner account, demo credentials and the workflows
# from ./workflows, imported with the n8n CLI. Then `n8n start`.
#   N8N_BOOTSTRAP=first-run  import once (a marker in the n8n volume remembers it)
#   N8N_BOOTSTRAP=always     re-import workflows on every start (credentials stay)
#   N8N_BOOTSTRAP=never      do nothing (when you edit the workflows in the editor)
set -eu
: "${N8N_OWNER_PASSWORD:?}" "${N8N_OWNER_EMAIL:?}"

# The owner is managed through env vars; n8n wants a bcrypt hash, computed here.
N8N_INSTANCE_OWNER_PASSWORD_HASH=$(node -e '
  const b = require("/usr/local/lib/node_modules/n8n/node_modules/bcryptjs");
  process.stdout.write(b.hashSync(process.env.N8N_OWNER_PASSWORD, 10));')
export N8N_INSTANCE_OWNER_MANAGED_BY_ENV=true N8N_INSTANCE_OWNER_EMAIL="$N8N_OWNER_EMAIL"
export N8N_INSTANCE_OWNER_FIRST_NAME=Demo N8N_INSTANCE_OWNER_LAST_NAME=Owner
export N8N_INSTANCE_OWNER_PASSWORD_HASH
unset N8N_OWNER_PASSWORD

ready() {
  node -e 'require("http").get("http://127.0.0.1:" + process.argv[1] + "/healthz/readiness",
    r => process.exit(r.statusCode === 200 ? 0 : 1)).on("error", () => process.exit(1))' "$1"
}

import_all() {
  if [ ! -f "$MARKER" ]; then
    creds=$(mktemp /tmp/creds.XXXXXX)
    node /bootstrap/render-credentials.js "$creds"
    n8n import:credentials --input="$creds"
    rm -f "$creds"
  fi
  n8n import:workflow --separate --input=/workflows
  # Publish every workflow except those that need a credential you add yourself (Gmail).
  # Sub-workflows first (meta.publishOrder), as n8n requires.
  for id in $(node -e '
    const fs = require("fs");
    const all = fs.readdirSync("/workflows").filter(f => f.endsWith(".json"))
      .map(f => JSON.parse(fs.readFileSync("/workflows/" + f, "utf8")))
      .filter(w => !(w.meta && w.meta.manualActivation))
      .sort((a, b) => a.meta.publishOrder - b.meta.publishOrder);
    console.log(all.map(w => w.id).join(" "));'); do
    n8n publish:workflow --id="$id"
  done
  touch "$MARKER"
}

MARKER=/home/node/.n8n/.bootstrapped
mode=${N8N_BOOTSTRAP:-first-run}
if [ "$mode" = always ] || { [ "$mode" = first-run ] && [ ! -f "$MARKER" ]; }; then
  # n8n initialises its database and encryption key on its first start, so start it once
  # on a private port (the container's health check watches 5678, so it stays unhealthy
  # until the import is done), import while it runs, then restart it in the foreground.
  N8N_PORT=5690 n8n start &
  pid=$!
  i=0
  until ready 5690; do
    i=$((i + 1)); [ "$i" -gt 120 ] && { echo "n8n did not become ready" >&2; exit 1; }
    sleep 1
  done
  import_all
  kill -TERM "$pid"
  wait "$pid" || true
fi
unset OPS_API_TOKEN N8N_WEBHOOK_TOKEN CRM_MOCK_TOKEN CHAT_MOCK_TOKEN MAILPIT_USER MAILPIT_PASSWORD
exec n8n start
