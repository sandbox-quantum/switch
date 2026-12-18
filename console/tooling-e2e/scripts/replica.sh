#!/usr/bin/env bash
# Start one switch-core replica of a two-replica stack, from this checkout:
# for `ephemeral-stack.sh --replicas 2`, and for the harness starting a replica
# again after a fault (`src/clients/replicas.ts`).
#
#   replica.sh <n>        n is 1 or 2
#
# Replica n serves :800n, with collaboration callbacks on :809n, and goes by
# the process id `replica-n-<suffix>` (POD_NAME), so the rows a process writes
# (its lease, the work it owns) say which replica wrote them. Its log is
# appended to switch-core-n.log, so one file holds every life of the replica.
#
# Runs the virtual environment's Python directly rather than through `uv run`,
# so the pid written to <n>.pid is the server's own and a signal sent to it
# reaches the server, not a wrapper.
#
# Needs the stack's environment, exported (the env file `ephemeral-stack.sh`
# generates), and:
#   SWITCH_E2E_REPLICAS_DIR    where <n>.pid is written
#   SWITCH_E2E_REPLICA_LOGS    where the logs and the shared assertion log go
set -euo pipefail

n="${1:?usage: replica.sh <n>}"
case "$n" in 1|2) ;; *) echo "replica.sh: no replica $n (1 or 2)" >&2; exit 2 ;; esac
: "${SWITCH_E2E_REPLICAS_DIR:?replica.sh: SWITCH_E2E_REPLICAS_DIR is not set}"
: "${SWITCH_E2E_REPLICA_LOGS:?replica.sh: SWITCH_E2E_REPLICA_LOGS is not set}"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
PYTHON="$REPO/core/.venv/bin/python"
[ -x "$PYTHON" ] || { echo "replica.sh: no virtual environment at $REPO/core/.venv (uv sync --project core)" >&2; exit 1; }

port=$((8000 + n))
log="$SWITCH_E2E_REPLICA_LOGS/switch-core-$n.log"
pidfile="$SWITCH_E2E_REPLICAS_DIR/$n.pid"
matchfile="$SWITCH_E2E_REPLICAS_DIR/$n.match"

# Server-under-test parameterization:
#   SWITCH_SERVER_CMD      command for replica 1 (and replica 2 unless overridden)
#   SWITCH_SERVER_CMD_B    optional command for replica 2 (mixed-replica runs)
#   SWITCH_SERVER_MATCH    optional ps substring for replica 1 (and replica 2 when sharing CMD)
#   SWITCH_SERVER_MATCH_B  optional ps substring for replica 2
default_match_for_cmd() {
  # Strip leading `env` / `KEY=VAL` / `uv run [flags]` wrappers so the match
  # targets the actual server executable rather than `env` or `uv`.
  local -a tokens
  read -r -a tokens <<<"$1"
  local i=0
  while [ "$i" -lt "${#tokens[@]}" ]; do
    local tok="${tokens[$i]}"
    case "$tok" in
      env) i=$((i + 1)) ;;
      *=*) i=$((i + 1)) ;;
      uv)
        i=$((i + 1))
        if [ "$i" -lt "${#tokens[@]}" ] && [ "${tokens[$i]}" = "run" ]; then
          i=$((i + 1))
        fi
        while [ "$i" -lt "${#tokens[@]}" ] && [[ "${tokens[$i]}" == -* ]]; do
          if [[ "${tokens[$i]}" == --project || "${tokens[$i]}" == --with || "${tokens[$i]}" == -p ]]; then
            i=$((i + 2))
          else
            i=$((i + 1))
          fi
        done
        ;;
      *) break ;;
    esac
  done
  if [ "$i" -lt "${#tokens[@]}" ]; then
    basename "${tokens[$i]}"
  else
    basename "${tokens[0]}"
  fi
}

server_cmd=""
explicit_match=""
if [ "$n" = 2 ] && [ -n "${SWITCH_SERVER_CMD_B:-}" ]; then
  server_cmd="$SWITCH_SERVER_CMD_B"
  explicit_match="${SWITCH_SERVER_MATCH_B:-}"
elif [ -n "${SWITCH_SERVER_CMD:-}" ]; then
  server_cmd="$SWITCH_SERVER_CMD"
  if [ "$n" = 2 ] && [ -n "${SWITCH_SERVER_MATCH_B:-}" ]; then
    explicit_match="$SWITCH_SERVER_MATCH_B"
  else
    explicit_match="${SWITCH_SERVER_MATCH:-}"
  fi
fi

if [ -n "$server_cmd" ]; then
  match_pattern="${explicit_match:-$(default_match_for_cmd "$server_cmd")}"
else
  match_pattern="switch_core.main"
fi

# Whether pid $1 is a replica, not just a live process: after a SIGKILL the
# system may give the dead replica's pid to something else.
is_replica() {
  local pat="$match_pattern"
  if [ -f "$matchfile" ]; then
    pat="$(cat "$matchfile")"
  fi
  ps -p "$1" -o command= 2>/dev/null | grep -Fq "$pat"
}

if [ -f "$pidfile" ] && is_replica "$(cat "$pidfile")"; then
  echo "replica.sh: replica $n is already running (pid $(cat "$pidfile"))" >&2
  exit 1
fi

cd "$REPO"
printf '%s\n' "$match_pattern" >"$matchfile"
if [ -n "$server_cmd" ]; then
  ANTITHESIS_SDK_LOCAL_OUTPUT="$SWITCH_E2E_REPLICA_LOGS/assertions.jsonl" \
  POD_NAME="replica-$n" \
  SERVER_PORT="$port" COLLABORATION_CALLBACK_PORT=$((8090 + n)) \
  GATEWAY_COOKIE_SECURE=false LOG_FORMAT=json \
    nohup sh -c "exec $server_cmd" >>"$log" 2>&1 </dev/null &
else
  ANTITHESIS_SDK_LOCAL_OUTPUT="$SWITCH_E2E_REPLICA_LOGS/assertions.jsonl" \
  POD_NAME="replica-$n" \
  SERVER_PORT="$port" COLLABORATION_CALLBACK_PORT=$((8090 + n)) \
  GATEWAY_COOKIE_SECURE=false LOG_FORMAT=json \
    nohup "$PYTHON" -m switch_core.main >>"$log" 2>&1 </dev/null &
fi
echo $! >"$pidfile"

for _ in $(seq 120); do
  curl -sf "localhost:$port/health" >/dev/null && exit 0
  is_replica "$(cat "$pidfile")" \
    || { echo "replica.sh: replica $n exited while starting; see $log" >&2; exit 1; }
  sleep 1
done
echo "replica.sh: replica $n did not come up on :$port; see $log" >&2
exit 1
