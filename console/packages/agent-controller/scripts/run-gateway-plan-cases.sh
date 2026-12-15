#!/usr/bin/env bash
# Runs the box's model provider login plans with the real CLIs against the
# recording gateway stub (see gateway-plan-cases.ts). Needs the agent-providers
# build (`pnpm --filter @switch-console/agent-providers run build`) and the
# stub image (agent-providers/tooling/gateway-stub/Dockerfile, tagged
# switch-gateway-stub:dev). DOCKER overrides the docker command, e.g.
# DOCKER="colima ssh -- docker". WORK must be a folder the docker host can mount.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
work="${WORK:-$HOME/.cache/switch-gateway-plan-cases}"
docker=(${DOCKER:-docker})
rm -rf "$work" && mkdir -p "$work/out"
(cd "$here" && pnpm exec tsx scripts/gateway-plan-cases.ts generate "$work/plans")
chmod -R a+rwX "$work"
cases=$(cd "$work/plans" && ls cases/*.sh | sed 's|^|/plans/|')
# shellcheck disable=SC2086
"${docker[@]}" run --rm --network none -e CASE_TIMEOUT="${CASE_TIMEOUT:-150}" \
  -v "$work/plans:/plans:ro" -v "$work/out:/out" "${IMAGE:-switch-gateway-stub:dev}" $cases
(cd "$here" && pnpm exec tsx scripts/gateway-plan-cases.ts check "$work/plans" "$work/out")
