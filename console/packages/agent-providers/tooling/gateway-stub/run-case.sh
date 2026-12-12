#!/usr/bin/env bash
# Run matrix cases against the recording gateway stub, inside the gateway-stub image.
#
#   run-case.sh <case file>...      e.g. cases/claude/anthropic.sh
#
# Each case file is sourced in a fresh HOME with STUB (the stub's base URL),
# PROMPT and OUT set. It points one CLI at the stub (environment, settings
# file or model profile, with fake `stubkey-…` keys) and defines `prompt`, one
# headless turn, and optionally `models`, the CLI's model listing. Each phase
# gets its own stub log, `$OUT/<cli>/<provider>.<phase>.jsonl`, and the CLI's
# output beside it (`.out`). With STUB_FORWARD_ORIGIN and STUB_FORWARD_KEY_FILE
# set, the stub forwards Bedrock runtime calls to the real host (a real turn).
set -uo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
OUT="${OUT:-/out}"
PORT="${STUB_PORT:-8080}"
export STUB="http://127.0.0.1:${PORT}"
export PROMPT="${PROMPT:-Reply with exactly one word: pong}"
TIMEOUT="${CASE_TIMEOUT:-120}"

run_phase() {
  local name="$1" phase="$2"
  local log="$OUT/$name.$phase.jsonl"
  mkdir -p "$(dirname "$log")"
  : >"$log"
  # A case may name the models the stub lists: a `# stub-models: a,b` line.
  local models
  models="$(sed -n 's/^# stub-models: *//p' "$case_file" | head -n 1)"
  env STUB_LOG="$log" ${models:+"STUB_MODELS=$models"} node "$here/stub.mjs" >/dev/null 2>"$OUT/$name.$phase.stub.err" &
  local stub=$!
  for _ in $(seq 50); do curl -s -o /dev/null "$STUB/__stub/health" && break; sleep 0.1; done
  # A fresh process: the case runs in a subshell and its own fresh HOME.
  (
    export HOME
    HOME="$(mktemp -d /tmp/home.XXXXXX)"
    cd "$HOME" || exit 1
    # A CLI that ignores its base URL and takes the proxy variables shows the
    # host it insists on as a refused CONNECT in the log.
    export HTTPS_PROXY="$STUB" HTTP_PROXY="$STUB" https_proxy="$STUB" http_proxy="$STUB" \
      NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost NODE_USE_ENV_PROXY=1
    # shellcheck disable=SC1090
    source "$case_file"
    if ! declare -F "$phase" >/dev/null; then echo "(no $phase phase)"; exit 0; fi
    # The phase runs in its own bash, so a case exports what it sets.
    export -f "$phase"
    timeout --kill-after=5 "$TIMEOUT" bash -c "$phase" </dev/null
    echo "exit: $?"
  ) >"$OUT/$name.$phase.out" 2>&1
  kill "$stub" 2>/dev/null
  wait "$stub" 2>/dev/null
  printf '%-28s %-7s %3d requests  %s\n' "$name" "$phase" "$(wc -l <"$log")" \
    "$(tail -n 1 "$OUT/$name.$phase.out")"
}

for case_file in "$@"; do
  [ -f "$case_file" ] || case_file="$here/$case_file"
  [ -f "$case_file" ] || { echo "No case file $1" >&2; exit 2; }
  name="$(basename "$(dirname "$case_file")")/$(basename "$case_file" .sh)"
  run_phase "$name" prompt
  run_phase "$name" models
done
