#!/usr/bin/env bash
# The environment a provider's CLI runs with in the scheduled CI lanes
# (provider-conformance.yml, and the provider lane in e2e.yml), from the
# repository secret PROVIDER_ENV_<ID>, given to this script as $PROVIDER_ENV.
#
#   PROVIDER_ENV="$(secret)" provider-env.sh <env file> <secrets file>
#
# The secret is KEY=VALUE lines; blank lines and # comments are skipped. Each
# line is checked and appended to <env file> ($GITHUB_ENV, or a file handed to
# the agent controller as --env-file). The value of every variable whose name
# says it is a secret (…KEY…, …TOKEN…, …SECRET…, …PASSWORD…, …CREDENTIAL…,
# …AUTH…, …HEADER…) is masked in the job's log and appended to <secrets file>,
# one per line, for a scan of what the job uploads. Settings such as a
# provider or model name are neither: the logs name them.
#
# Then each CLI's self-update is turned off, unless the secret says otherwise,
# so a run stays on the version it installed.
set -euo pipefail

env_file="${1:?usage: provider-env.sh <env file> <secrets file>}"
secrets_file="${2:?usage: provider-env.sh <env file> <secrets file>}"
[ -n "${PROVIDER_ENV:-}" ] || { echo "PROVIDER_ENV is empty: the provider's secret is not set." >&2; exit 1; }

given=" "
line_number=0
while IFS= read -r line || [ -n "$line" ]; do
  line_number=$((line_number + 1))
  line="${line%$'\r'}"
  case "$line" in '' | '#'*) continue ;; esac
  key="${line%%=*}"
  value="${line#*=}"
  if [ "$key" = "$line" ] || ! [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    # The line itself is not printed: it may hold a key.
    echo "Line $line_number of the provider's secret is not KEY=VALUE." >&2
    exit 1
  fi
  case "$key" in
    PATH | HOME | GITHUB_* | RUNNER_*)
      echo "The provider's secret may not set $key." >&2
      exit 1 ;;
  esac
  case "$key" in
    *KEY* | *TOKEN* | *SECRET* | *PASSWORD* | *CREDENTIAL* | *AUTH* | *HEADER*)
      if [ -n "$value" ]; then
        echo "::add-mask::$value"
        printf '%s\n' "$value" >>"$secrets_file"
      fi ;;
  esac
  printf '%s=%s\n' "$key" "$value" >>"$env_file"
  given="$given$key "
done <<<"$PROVIDER_ENV"

for setting in COPILOT_AUTO_UPDATE=false FACTORY_DROID_AUTO_UPDATE_ENABLED=false \
  JUNIE_SKIP_UPDATE_CHECK=1 PI_SKIP_VERSION_CHECK=1 VIBE_ENABLE_UPDATE_CHECKS=false; do
  case "$given" in *" ${setting%%=*} "*) ;; *) printf '%s\n' "$setting" >>"$env_file" ;; esac
done
