#!/usr/bin/env bash
# Run the harness against a fresh, throwaway Switch stack built from this
# checkout: new Postgres and Mattermost volumes, migrations, switch-core on the
# host, then the chosen lane, then teardown.
#
#   just e2e-fast                 the fast lane (no provider, no Console)
#   just e2e-provider             the provider lane, on a headless agent controller
#   just e2e-browser              the browser lane: the gateway UI in headless Chromium
#   just e2e-agentic              the agentic lane: scenario files, a driver and a judge model
#   just e2e-explore              the explore lane: Bombadil drives the gateway UI at random
#   just e2e-fast --keep          leave the stack running afterwards
#   just e2e-fast --replicas 2    two switch-core replicas behind HAProxy
#   just e2e-fast -- <vitest args> pass arguments through to vitest
#
# The provider lane also builds console/packages and starts an agent controller
# on the host, which runs the agent's sessions with a real provider CLI. The CLI
# must be installed and signed in for the user running this, or its key given in
# the file SWITCH_E2E_PROVIDER_ENV_FILE names (passed to the controller as
# --env-file). SWITCH_E2E_AGENT_TYPE picks the provider (default opencode).
#
# Secrets are generated per run into a temporary env file. The repository's
# own .env is never read or written, so this cannot rotate a developer's live
# secrets or pick up a stale value from them.
#
# The browser and explore lanes also build the gateway UI from gateway/ and
# serve it with `vite preview` on :4173, whose proxy sends its /gateway requests
# to :8000 as nginx does in a deployment, and install Playwright's Chromium.
# SWITCH_E2E_EXPLORE_TIME_LIMIT sets how long the explore lane explores (5m).
# The browser lane's server has every flag the role matrix's pages need.
#
# With --replicas 2, two switch-core processes run from this checkout on :8001
# and :8002 (collaboration callbacks on :8091 and :8092), behind HAProxy in a
# container on :8000 and :8081 (scripts/haproxy.cfg): round robin, no
# stickiness, WebSockets passed through. Each logs to its own file and the
# harness reads both; their assertions go to one shared file.
#
# Ports 4173, 5432, 8000, 8065 and 8081 must be free: stop a local stack first.
# With two replicas, so must 8001, 8002, 8091 and 8092.
# Logs and the JUnit report go to build/e2e/ephemeral/ (or $E2E_OUT); the env
# file, the controller's state and the agent's working directory go to a
# temporary directory, so the output holds nothing secret by construction.
# The fast lane reads the database after each scenario with
# properties/history/check.sh and fails the scenario on a delivery property its
# rows break.
# On exit the output is scanned for every secret the run used, and
# .secret-scan-passed is written there only if none turned up: CI uploads the
# output only when that file exists.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
HARNESS="$REPO/console/tooling-e2e"
OUT="${E2E_OUT:-$REPO/build/e2e/ephemeral}"
LANE="${SWITCH_E2E_LANE:-fast}"
# The agentic lane runs on the provider lane's setup: a real session on an
# agent controller.
NEEDS_CONTROLLER=0
FOLLOW_WINDOW_SECONDS=20
case "$LANE" in provider|agentic) NEEDS_CONTROLLER=1 ;; esac
KEEP=0
REPLICAS=1
VITEST_ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --keep) KEEP=1 ;;
    --replicas)
      [ $# -ge 2 ] || { echo "--replicas needs a count" >&2; exit 2; }
      REPLICAS="$2"; shift
      case "$REPLICAS" in 1|2) ;; *) echo "--replicas is 1 or 2, not $REPLICAS" >&2; exit 2 ;; esac
      ;;
    --) shift; VITEST_ARGS=("$@"); break ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

for tool in docker uv openssl curl jq lsof; do
  command -v "$tool" >/dev/null || { echo "$tool is required but not on PATH." >&2; exit 1; }
done
PORTS=(4173 5432 8000 8065 8081)
[ "$LANE" = agentic ] && PORTS+=(8066)
[ "$REPLICAS" = 2 ] && PORTS+=(8001 8002 8091 8092 9999)
for port in "${PORTS[@]}"; do
  if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "Port $port is in use. Stop your local stack first ('just down', and any 'just run')." >&2
    exit 1
  fi
done

rm -rf "$OUT"; mkdir -p "$OUT"
# Absolute, for what is handed to the server and to `uv run --project`, which do not start here.
OUT="$(cd "$OUT" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/switch-e2e.XXXXXX")"
chmod 700 "$WORK"
ENV_FILE="$WORK/stack.env"
# Every secret the run uses, one per line, for the scan of $OUT on exit.
SECRETS="$WORK/secrets"
: >"$SECRETS"

cd "$REPO"
COMPOSE=(docker compose -p switch-e2e-ephemeral -f deploy/local/docker-compose.yml
         -f deploy/local/docker-compose.e2e-mattermost.yml
         --env-file "$ENV_FILE" --project-directory .)
# One per replica, in order.
SERVER_PIDS=()
SERVER_LOGS=()
PROXY="switch-e2e-ephemeral-haproxy"
# With two replicas: each one's current pid, rewritten when the harness starts
# one again after a fault (scripts/replica.sh).
REPLICAS_DIR=""
CONTROLLER_PID=""
UI_PID=""
FAKE_SLACK_PID=""
# The replicas' current pids. They are not this shell's children once the
# harness has started one again, so they are waited for by polling.
replica_pids() {
  [ -n "$REPLICAS_DIR" ] || return 0
  cat "$REPLICAS_DIR"/*.pid 2>/dev/null | tr '\n' ' '
}
stop_replicas() {
  local pid pids
  pids="$(replica_pids)"
  [ -n "$pids" ] || return 0
  for pid in $pids; do
    # A paused replica takes no SIGTERM until it runs again.
    kill -CONT "$pid" 2>/dev/null
    kill "$pid" 2>/dev/null
  done
  for _ in $(seq 30); do
    for pid in $pids; do kill -0 "$pid" 2>/dev/null && break; pid=""; done
    [ -z "$pid" ] && return 0
    sleep 1
  done
  for pid in $pids; do kill -KILL "$pid" 2>/dev/null; done
}
cleanup() {
  local status=$?
  # Every step runs whatever the one before it did: a process that exits
  # non-zero on SIGTERM must not skip the teardown, the scan or the removal
  # of $WORK.
  set +e
  if [ "$KEEP" = 0 ]; then
    [ -n "$UI_PID" ] && kill "$UI_PID" 2>/dev/null && wait "$UI_PID" 2>/dev/null
    [ -n "$CONTROLLER_PID" ] && kill "$CONTROLLER_PID" 2>/dev/null && wait "$CONTROLLER_PID" 2>/dev/null
    [ -n "$FAKE_SLACK_PID" ] && kill "$FAKE_SLACK_PID" 2>/dev/null && wait "$FAKE_SLACK_PID" 2>/dev/null
    for pid in ${SERVER_PIDS[@]+"${SERVER_PIDS[@]}"}; do
      kill "$pid" 2>/dev/null && wait "$pid" 2>/dev/null
    done
    stop_replicas
    if [ "$REPLICAS" = 2 ]; then
      docker logs "$PROXY" >"$OUT/haproxy.log" 2>&1
      docker rm -f "$PROXY" >/dev/null 2>&1
    fi
    "${COMPOSE[@]}" down -v >/dev/null 2>&1 || true
  else
    local proxy="" behind=""
    [ "$REPLICAS" = 2 ] && { proxy="docker rm -f $PROXY; "; behind=", behind HAProxy"; }
    echo "Left running: switch-core :8000 (pid ${SERVER_PIDS[*]-}$behind), Mattermost :8065${CONTROLLER_PID:+, agent controller (pid $CONTROLLER_PID)}${UI_PID:+, gateway UI :4173 (pid $UI_PID)}."
    echo "Secrets and state for this stack: $WORK. Tear down with:"
    echo "  kill ${SERVER_PIDS[*]-} $(replica_pids) $CONTROLLER_PID $UI_PID; $proxy${COMPOSE[*]} down -v; rm -rf $WORK"
  fi
  if "$HARNESS/scripts/scan-artifacts.sh" "$OUT" <"$SECRETS"; then
    : >"$OUT/.secret-scan-passed"
  else
    status=1
  fi
  [ "$KEEP" = 0 ] && rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT

cp "$REPO/.env.example" "$ENV_FILE"
"$REPO/deploy/local/generate-env-secrets.sh" "$ENV_FILE" e2e
# Agent secrets on in every lane, so the fast lane probes their routes.
sed -i.bak -e "s|^FEATURE_FLAGS_ENABLED=.*|FEATURE_FLAGS_ENABLED=agent_secrets|" "$ENV_FILE"
rm -f "$ENV_FILE.bak"
if [ "$LANE" = browser ]; then
  # Every flag a page of the role matrix (gateway/src/routes/roleMatrix.ts)
  # needs, so every page is there to open: cloud machines, which getting
  # started on the web follows (agent management is always on), and skills
  # for a skill's page.
  sed -i.bak -e "s|^FEATURE_FLAGS_ENABLED=.*|FEATURE_FLAGS_ENABLED=hosted_agents,skills,agent_secrets|" "$ENV_FILE"
  rm -f "$ENV_FILE.bak"
elif [ "$NEEDS_CONTROLLER" = 0 ]; then
  # A follow-up window short enough for a scenario to wait out.
  printf 'FOLLOW_THE_CONVERSATION_WINDOW_SECONDS=%s\n' "$FOLLOW_WINDOW_SECONDS" >>"$ENV_FILE"
  # Zulip offered, for the scenario that checks its guided setup against a
  # stand-in Zulip on localhost (src/fast/zulip-setup.ts), which the outbound
  # policy from .env.example lets the server reach.
  sed -i.bak -e "s|^FEATURE_FLAGS_ENABLED=.*|FEATURE_FLAGS_ENABLED=zulip_messaging|" "$ENV_FILE"
  rm -f "$ENV_FILE.bak"
else
  # Mentions only on the controller lanes: there an agentic scenario's
  # unaddressed setup message would otherwise become a follow-up.
  printf 'DECISION_DEFAULT_ROUTING=mentions_only\n' >>"$ENV_FILE"
  # The providers past the first five are offered only with this flag on
  # (core's providers/registry.py), and the agent could not be created
  # without it.
  case "${SWITCH_E2E_AGENT_TYPE:-opencode}" in
    opencode|claude-code|codex|antigravity|cursor) ;;
    *) sed -i.bak -e "s|^FEATURE_FLAGS_ENABLED=.*|FEATURE_FLAGS_ENABLED=additional_agent_providers,agent_secrets|" "$ENV_FILE"
       rm -f "$ENV_FILE.bak" ;;
  esac
fi
# The harness makes its own accounts by signing up, as people do: sign-up on,
# landing in the default workspace (GATEWAY_SIGNUP_MODE's default), with an
# hourly cap well above the accounts a run makes, since the cap counts every
# account created and a --keep stack may be run against again.
printf 'GATEWAY_SIGNUP_ENABLED=true\nGATEWAY_SIGNUP_MAX_PER_HOUR=1000\n' >>"$ENV_FILE"
# One organization per person and one workspace per organization, as on
# Switch Cloud: the organizations and role-matrix scenarios expect the refusals.
printf 'GATEWAY_ONE_ORGANIZATION_ONE_WORKSPACE=true\n' >>"$ENV_FILE"
# Account-lifecycle scenarios exercise self-service account deletion on this
# isolated local stack (no shared WorkOS environment).
printf 'GATEWAY_ALLOW_ACCOUNT_DELETION=true\n' >>"$ENV_FILE"
chmod 600 "$ENV_FILE"
set -a; source "$ENV_FILE"; set +a

# A secret's value, and each part of it, since SECRET_KEYS is `label:key,…`.
# One layer of surrounding quotes is dropped, as the env file's reader drops it:
# the logs hold the bare value.
remember_secrets() {
  local value
  for value in "$@"; do
    case "$value" in
      \"*\") value="${value#\"}"; value="${value%\"}" ;;
      \'*\') value="${value#\'}"; value="${value%\'}" ;;
    esac
    printf '%s\n' "$value" >>"$SECRETS"
    tr ',:' '\n\n' <<<"$value" >>"$SECRETS"
  done
}
while IFS='=' read -r key value; do
  case "$key" in *SECRET*|*PASSWORD*|*TOKEN*|*_KEY|*_KEYS) remember_secrets "$value" ;; esac
done < <(grep -E '^[A-Z0-9_]+=' "$ENV_FILE")
# The provider file's keys and tokens, but not its settings: a provider or
# model name (GOOSE_PROVIDER=anthropic) is no secret, and the logs name it.
if [ -n "${SWITCH_E2E_PROVIDER_ENV_FILE:-}" ] && [ -r "$SWITCH_E2E_PROVIDER_ENV_FILE" ]; then
  while IFS='=' read -r key value; do
    case "$key" in *SECRET*|*PASSWORD*|*TOKEN*|*KEY*|*CREDENTIAL*|*AUTH*|*HEADER*) remember_secrets "$value" ;; esac
  done < <(grep -E '^[A-Za-z0-9_]+=' "$SWITCH_E2E_PROVIDER_ENV_FILE")
fi


echo "Starting a fresh stack (Postgres, Mattermost)…"
"${COMPOSE[@]}" down -v >/dev/null 2>&1 || true
"${COMPOSE[@]}" up -d --build >"$OUT/compose-up.log" 2>&1 \
  || { echo "docker compose up failed; see $OUT/compose-up.log" >&2; exit 1; }

for _ in $(seq 60); do
  "${COMPOSE[@]}" exec -T postgres pg_isready -q >/dev/null 2>&1 && break; sleep 1
done
uv run --project core alembic -c core/alembic.ini upgrade head >"$OUT/migrate.log" 2>&1 \
  || { echo "migrations failed; see $OUT/migrate.log" >&2; exit 1; }

# JSON, so the harness can read back what the server logged during each
# scenario (SWITCH_E2E_SERVER_LOG): one record per line, timed to the
# millisecond. `jq -r '"\(.timestamp) \(.status) \(.message)"'` reads it.
# The server's assertions (Antithesis SDK local mode) are logged here, and read
# after the fast lane by properties/history/assertions.py.
start_server() {
  local port="$1" callback_port="$2" log="$3"
  # The browser lanes serve the UI with `vite preview` on :4173, but the env
  # file's FRONTEND_BASE_URL names the dev server (:5173), so the preview's
  # origin is added for the origin check on cookie requests and sign-in.
  if [ -n "${SWITCH_SERVER_CMD:-}" ]; then
    ANTITHESIS_SDK_LOCAL_OUTPUT="$OUT/assertions.jsonl" \
    GATEWAY_EXTRA_ORIGINS='["http://127.0.0.1:4173"]' \
    SERVER_PORT="$port" COLLABORATION_CALLBACK_PORT="$callback_port" \
    GATEWAY_COOKIE_SECURE=false LOG_FORMAT=json \
      sh -c "exec $SWITCH_SERVER_CMD" >"$log" 2>&1 &
  else
    ANTITHESIS_SDK_LOCAL_OUTPUT="$OUT/assertions.jsonl" \
    GATEWAY_EXTRA_ORIGINS='["http://127.0.0.1:4173"]' \
    SERVER_PORT="$port" COLLABORATION_CALLBACK_PORT="$callback_port" \
    GATEWAY_COOKIE_SECURE=false LOG_FORMAT=json uv run --project core python -m switch_core.main \
      >"$log" 2>&1 &
  fi
  SERVER_PIDS+=($!)
  SERVER_LOGS+=("$log")
  for _ in $(seq 120); do curl -sf "localhost:$port/health" >/dev/null && break; sleep 1; done
  curl -sf "localhost:$port/health" >/dev/null \
    || { echo "switch-core on :$port did not come up; see $log" >&2; exit 1; }
}

if [ "$LANE" = agentic ]; then
  SLACK_SIM_SIGNING_SECRET="$(openssl rand -hex 16)"
  printf '%s\n' "$SLACK_SIM_SIGNING_SECRET" >>"$SECRETS"
  echo "Starting Fake Slack server on 127.0.0.1:8066…"
  uv run --project core python "$HARNESS/fake-slack/server.py" \
    --host 127.0.0.1 --port 8066 \
    --events-url http://127.0.0.1:8000/messaging/slack/events \
    --signing-secret "$SLACK_SIM_SIGNING_SECRET" \
    --team-id T_FAKE \
    >"$OUT/fake-slack.log" 2>&1 &
  FAKE_SLACK_PID=$!
  for _ in $(seq 30); do curl -sf http://127.0.0.1:8066/_control/health >/dev/null && break; sleep 1; done
  curl -sf http://127.0.0.1:8066/_control/health >/dev/null \
    || { echo "Fake Slack server did not come up; see $OUT/fake-slack.log" >&2; exit 1; }
  export SLACK_API_BASE_URL="http://127.0.0.1:8066/api"
  export SLACK_APP_CLIENT_ID="fake-slack-client-id"
  export SLACK_APP_CLIENT_SECRET="fake-slack-client-secret"
  export SLACK_APP_SIGNING_SECRET="$SLACK_SIM_SIGNING_SECRET"
  export MESSAGING_PUBLIC_URL="http://127.0.0.1:8000"
  export SLACK_SIM_URL="http://127.0.0.1:8066"
fi

if [ "$REPLICAS" = 1 ]; then
  echo "Starting switch-core from this checkout…"
  start_server 8000 8081 "$OUT/switch-core.log"
else
  # One after the other: the first runs the start-up work (the bootstrap
  # admin, the default workspace) alone, as a rolling deploy would.
  echo "Starting two switch-core replicas from this checkout…"
  REPLICAS_DIR="$WORK/replicas"
  mkdir -p "$REPLICAS_DIR"
  export SWITCH_E2E_REPLICAS_DIR="$REPLICAS_DIR" SWITCH_E2E_REPLICA_LOGS="$OUT"
  for n in 1 2; do
    "$HARNESS/scripts/replica.sh" "$n" || exit 1
    SERVER_LOGS+=("$OUT/switch-core-$n.log")
  done
  echo "Starting HAProxy in front of them…"
  docker rm -f "$PROXY" >/dev/null 2>&1 || true
  # Docker Desktop and OrbStack define host.docker.internal; Linux Docker
  # needs it mapped to the host gateway. :9999 is HAProxy's runtime API, for
  # the harness to take a replica out of rotation; on loopback only.
  docker run -d --name "$PROXY" --add-host host.docker.internal:host-gateway \
    -p 8000:8000 -p 8081:8081 -p 127.0.0.1:9999:9999 \
    -v "$HARNESS/scripts/haproxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro" \
    haproxy:3.0-alpine >"$OUT/haproxy-start.log" 2>&1 \
    || { echo "HAProxy did not start; see $OUT/haproxy-start.log" >&2; exit 1; }
  for _ in $(seq 30); do curl -sf localhost:8000/health >/dev/null && break; sleep 1; done
  curl -sf localhost:8000/health >/dev/null \
    || { docker logs "$PROXY" >"$OUT/haproxy.log" 2>&1
         echo "switch-core is not reachable through HAProxy; see $OUT/haproxy.log" >&2; exit 1; }
fi

echo "Waiting for the Mattermost bridge to be registered…"
for _ in $(seq 150); do
  "${COMPOSE[@]}" logs setup 2>&1 | grep -q "Setup complete" && break; sleep 2
done
"${COMPOSE[@]}" logs setup 2>&1 | grep -q "Setup complete" \
  || { "${COMPOSE[@]}" logs setup >"$OUT/setup.log" 2>&1
       echo "Mattermost setup never completed; see $OUT/setup.log" >&2; exit 1; }

# The harness posts as the Mattermost human the setup container created. A
# session token from logging in authenticates exactly as a personal access
# token does, and dies with the stack.
MATTERMOST_TOKEN="$(curl -sf -D - -o /dev/null -H 'Content-Type: application/json' \
  -d "$(jq -n --arg u "$MATTERMOST_USER" --arg p "$MATTERMOST_USER_PASSWORD" '{login_id: $u, password: $p}')" \
  http://localhost:8065/api/v4/users/login | tr -d '\r' | awk -F': ' 'tolower($1)=="token" {print $2}')"
[ -n "$MATTERMOST_TOKEN" ] || { echo "could not log in to Mattermost as $MATTERMOST_USER" >&2; exit 1; }

if [ "$LANE" = agentic ]; then
  echo "Installing simulated Slack workspace (OAuth + webhook mode)…"
  SLACK_COOKIES="$WORK/slack-admin.cookies"
  curl -sf -c "$SLACK_COOKIES" -H 'Content-Type: application/json' -H 'Origin: http://localhost:5173' \
    -d "$(jq -n --arg e "$GATEWAY_ADMIN_EMAIL" --arg p "$GATEWAY_ADMIN_PASSWORD" '{email: $e, password: $p}')" \
    http://127.0.0.1:8000/gateway/auth/login >/dev/null
  SLACK_INSTALL_RESP="$(curl -sS -w '\n%{http_code}' -b "$SLACK_COOKIES" \
    -X POST -H 'Origin: http://localhost:5173' \
    http://127.0.0.1:8000/gateway/messaging-apps/slack/install)"
  SLACK_INSTALL_CODE="${SLACK_INSTALL_RESP##*$'\n'}"
  SLACK_INSTALL_BODY="${SLACK_INSTALL_RESP%$'\n'*}"
  if [ "$SLACK_INSTALL_CODE" -lt 200 ] || [ "$SLACK_INSTALL_CODE" -ge 300 ]; then
    echo "Failed to start simulated Slack install (HTTP $SLACK_INSTALL_CODE): $SLACK_INSTALL_BODY" >&2
    exit 1
  fi
  SLACK_OAUTH_STATE="$(python3 -c 'import json, sys, urllib.parse; u = json.loads(sys.stdin.read())["authorize_url"]; print(urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)["state"][0])' <<<"$SLACK_INSTALL_BODY")"
  SLACK_CB_RESP="$(curl -sS -w '\n%{http_code}' \
    "http://127.0.0.1:8000/messaging/slack/oauth/callback?code=fake-e2e-code&state=${SLACK_OAUTH_STATE}")"
  SLACK_CB_CODE="${SLACK_CB_RESP##*$'\n'}"
  if [ "$SLACK_CB_CODE" -lt 200 ] || [ "$SLACK_CB_CODE" -ge 300 ]; then
    echo "Failed to complete simulated Slack OAuth callback (HTTP $SLACK_CB_CODE): ${SLACK_CB_RESP%$'\n'*}" >&2
    exit 1
  fi
fi
remember_secrets "$MATTERMOST_TOKEN"

PROVIDER_ENV=()
if [ "$NEEDS_CONTROLLER" = 1 ]; then
  echo "Building the agent controller…"
  (cd "$REPO/console" && pnpm -r --filter './packages/**' run build) >"$OUT/console-build.log" 2>&1 \
    || { echo "console package build failed; see $OUT/console-build.log" >&2; exit 1; }

  JAR="$WORK/gateway.cookies"
  # X-Switch-Client: the gateway's Origin check passes a request with no
  # Origin (a script's) only when it names its client.
  curl -sf -c "$JAR" -o /dev/null -H 'Content-Type: application/json' -H 'X-Switch-Client: e2e' \
    -d "$(jq -n --arg e "$GATEWAY_ADMIN_EMAIL" --arg p "$GATEWAY_ADMIN_PASSWORD" '{email: $e, password: $p}')" \
    http://localhost:8000/gateway/auth/login \
    || { echo "could not sign in to the gateway as $GATEWAY_ADMIN_EMAIL" >&2; exit 1; }
  CONTROLLER="$(curl -sf -b "$JAR" -H 'Content-Type: application/json' -H 'X-Switch-Client: e2e' \
    -d "$(jq -n --arg os "$(uname -s | tr '[:upper:]' '[:lower:]')" --arg arch "$(uname -m)" \
             --arg osv "$(uname -r)" \
             '{name: "e2e-controller", kind: "console", version: "e2e",
               platform: {os: $os, arch: $arch, os_version: $osv}}')" \
    http://localhost:8000/gateway/management/controllers)" \
    || { echo "could not create an agent controller" >&2; exit 1; }
  rm -f "$JAR"
  CONTROLLER_ID="$(jq -r .controller_id <<<"$CONTROLLER")"
  remember_secrets "$(jq -r .credential <<<"$CONTROLLER")"

  echo "Starting the agent controller…"
  CONTROLLER_ARGS=(run --data-dir "$WORK/controller" --controller-id "$CONTROLLER_ID"
                   --server http://localhost:8000 --credential-stdin)
  if [ -n "${SWITCH_E2E_PROVIDER_ENV_FILE:-}" ]; then
    CONTROLLER_ARGS+=(--env-file "$SWITCH_E2E_PROVIDER_ENV_FILE")
  fi
  # The credential goes in on stdin and is never written to disk.
  jq -r .credential <<<"$CONTROLLER" | SWITCH_CONTROLLER_LOG_LEVEL=info \
    node "$REPO/console/packages/agent-controller/dist/cli.mjs" "${CONTROLLER_ARGS[@]}" \
    >"$OUT/controller.log" 2>&1 &
  CONTROLLER_PID=$!
  unset CONTROLLER

  # A controller that exits at once (bad credential, missing build, unreadable
  # --env-file) would otherwise surface two minutes later as a placement timeout.
  for _ in $(seq 60); do
    kill -0 "$CONTROLLER_PID" 2>/dev/null || break
    grep -q "Connected to Switch" "$OUT/controller.log" && break
    sleep 1
  done
  if ! kill -0 "$CONTROLLER_PID" 2>/dev/null || ! grep -q "Connected to Switch" "$OUT/controller.log"; then
    echo "The agent controller did not connect to Switch; its log ($OUT/controller.log):" >&2
    tail -n 40 "$OUT/controller.log" >&2
    exit 1
  fi

  # Place the agent's working directory under the controller's own workspaces
  # folder so device policy allows it without touching $HOME/.switch.
  AGENT_DIR="$WORK/controller/workspaces/agent-dir"
  mkdir -p "$AGENT_DIR"
  PROVIDER_ENV=(SWITCH_E2E_CONTROLLER_ID="$CONTROLLER_ID" SWITCH_E2E_AGENT_DIR="$AGENT_DIR")
fi

BROWSER_ENV=()
if [ "$LANE" = browser ] || [ "$LANE" = explore ]; then
  echo "Building the gateway UI…"
  (cd "$REPO/gateway" && npm ci --no-audit --no-fund && npm run build) >"$OUT/gateway-build.log" 2>&1 \
    || { echo "gateway UI build failed; see $OUT/gateway-build.log" >&2; exit 1; }
  (cd "$HARNESS" && pnpm exec playwright install chromium) >"$OUT/playwright-install.log" 2>&1 \
    || { echo "installing Playwright's Chromium failed; see $OUT/playwright-install.log" >&2; exit 1; }
  (cd "$REPO/gateway" && exec node_modules/.bin/vite preview --host 127.0.0.1 --port 4173 --strictPort) \
    >"$OUT/gateway-ui.log" 2>&1 &
  UI_PID=$!
  for _ in $(seq 30); do curl -sf localhost:4173/ >/dev/null && break; sleep 1; done
  curl -sf localhost:4173/ >/dev/null \
    || { echo "the gateway UI did not come up; see $OUT/gateway-ui.log" >&2; exit 1; }
  BROWSER_ENV=(SWITCH_GATEWAY_UI_URL=http://127.0.0.1:4173)
fi

echo "Running the $LANE lane…"
status=0
(
  cd "$HARNESS"
  if [ ${#PROVIDER_ENV[@]} -gt 0 ]; then export "${PROVIDER_ENV[@]}"; fi
  if [ ${#BROWSER_ENV[@]} -gt 0 ]; then export "${BROWSER_ENV[@]}"; fi
  # The credentials the harness is issued, for the scan on exit.
  export SWITCH_E2E_SECRETS_FILE="$SECRETS"
  # What the server logs, so a scenario during which it logs an error fails.
  # Every replica's, separated by commas.
  SWITCH_E2E_SERVER_LOG="$(IFS=,; echo "${SERVER_LOGS[*]}")"
  export SWITCH_E2E_SERVER_LOG
  # What the replica fault scenarios act on (src/clients/replicas.ts); with
  # one server, that they have nothing to act on.
  if [ "$REPLICAS" = 2 ]; then
    export SWITCH_E2E_HAPROXY_ADMIN=127.0.0.1:9999
  else
    export SWITCH_E2E_NO_REPLICAS=1
  fi
  # The delivery history check, which reads the stack's database (DB_* above).
  if [ "$LANE" = fast ] || [ "$LANE" = agentic ]; then
    export SWITCH_E2E_HISTORY_CHECK="$REPO/properties/history/check.sh"
  fi
  # Screenshots of failed pages, and agentic transcripts and verdicts.
  export SWITCH_E2E_OUTPUT_DIR="$OUT"
  # The follow-up window the server was started with, for the scenario that waits it out.
  [ "$NEEDS_CONTROLLER" = 0 ] && [ "$LANE" != browser ] && export SWITCH_E2E_FOLLOW_WINDOW_SECONDS="$FOLLOW_WINDOW_SECONDS"
  # SWITCH_API_URL is IPv4 by address: `localhost` may resolve to ::1, which Docker reaches
  # through its own port forwarder rather than HAProxy's listener.
  SWITCH_E2E_LANE="$LANE" \
  SWITCH_E2E_ENVIRONMENT=ephemeral \
  SWITCH_E2E_STRICT=1 \
  SWITCH_API_URL=http://127.0.0.1:8000 \
  SWITCH_GATEWAY_ADMIN_EMAIL="$GATEWAY_ADMIN_EMAIL" \
  SWITCH_GATEWAY_ADMIN_PASSWORD="$GATEWAY_ADMIN_PASSWORD" \
  SWITCH_AGENT_REGISTRATION_TOKEN="$AGENT_REGISTRATION_TOKEN" \
  MATTERMOST_URL=http://localhost:8065 \
  MATTERMOST_TOKEN="$MATTERMOST_TOKEN" \
  MATTERMOST_TEAM="$MATTERMOST_TEAM_NAME" \
    pnpm exec vitest run --reporter=verbose --reporter=junit \
      --outputFile.junit="$OUT/junit.xml" ${VITEST_ARGS[@]+"${VITEST_ARGS[@]}"}
) || status=$?

# The assertions the server made while the whole fast lane ran (not a filtered
# run, which may never reach them): an `always` that was false or an
# `unreachable` that was reached fails the run, and so does an assertion the lane
# is known to reach going uncalled, which says the code is no longer there. The
# `sometimes` the lane cannot reach (retention, a leave) are not required.
if [ "$LANE" = fast ] && [ ${#VITEST_ARGS[@]} -eq 0 ]; then
  echo "Checking the run's assertions…"
  uv run --project core python "$REPO/properties/history/assertions.py" "$OUT/assertions.jsonl" \
    --called "reached: an event is not stored for an agent that left the room or already has it" \
    || status=1
elif [ "$LANE" = agentic ] && [ -f "$OUT/assertions.jsonl" ]; then
  echo "Checking the agentic run's assertions…"
  uv run --project core python "$REPO/properties/history/assertions.py" "$OUT/assertions.jsonl" \
    || status=1
fi

if [ "$status" != 0 ]; then
  echo "The $LANE lane failed. switch-core log: ${SERVER_LOGS[*]}" >&2
  [ "$REPLICAS" = 2 ] && echo "HAProxy log: $OUT/haproxy.log" >&2
  [ "$NEEDS_CONTROLLER" = 1 ] && echo "Agent controller log: $OUT/controller.log" >&2
  [ "$LANE" = browser ] && echo "Screenshots of failed pages: $OUT/screenshots" >&2
  [ "$LANE" = explore ] && echo "The explorer's trace: pnpm --dir $HARNESS exec bombadil browser inspect $OUT/explore" >&2
fi
exit "$status"
