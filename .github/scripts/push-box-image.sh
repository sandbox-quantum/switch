#!/usr/bin/env bash
# Pushes one architecture's box image to GHCR, for box-images-release.yml and
# box-images-dev.yml.
#
#   push-box-image.sh <local image> <target> <arch> [<amd64 target>]
#
# Each image's arm64 and amd64 builds run at once on runners of their own and
# push to the same repository, sharing some layers. When the two uploads
# overlap, GHCR now and then refuses the second one's manifest with `blob
# unknown` for a layer it had just answered as already there. So:
#
# - arm64 waits for amd64's image to be in the registry before it pushes
#   (`<amd64 target>`), so the two uploads don't overlap. The builds still run
#   at the same time. It waits at most WAIT_FOR_S; past that, or with amd64
#   gone, it pushes anyway, with a warning, and the retries cover it.
# - The push is tried up to five times (four retries), RETRY_DELAYS_S apart.
#   Pushing the same image again is safe: the registry keeps one copy per
#   digest.
# - Once pushed, the tag must name the digest the push reported (read back
#   from the registry), or this fails.
set -euo pipefail

local_image=$1
target=$2
arch=$3
amd64_target=${4:-}
wait_for_s=${WAIT_FOR_S:-1200}
read -r -a delays <<< "${RETRY_DELAYS_S:-10 30 60 120}"

if [ "$arch" = arm64 ] && [ -n "$amd64_target" ]; then
  waited=0
  until docker manifest inspect "$amd64_target" > /dev/null 2>&1; do
    if [ "$waited" -ge "$wait_for_s" ]; then
      echo "::warning::$amd64_target isn't in the registry after ${wait_for_s}s; pushing arm64 anyway"
      break
    fi
    sleep "${POLL_S:-15}"
    waited=$((waited + ${POLL_S:-15}))
  done
  echo "Waited ${waited}s for $amd64_target"
fi

docker image tag "$local_image" "$target"
log=$(mktemp)
attempt=1
until docker push "$target" | tee "$log"; do
  if [ "$attempt" -gt "${#delays[@]}" ]; then
    echo "::error::docker push $target failed $attempt times" >&2
    exit 1
  fi
  delay=${delays[$((attempt - 1))]}
  echo "::warning::docker push $target failed (attempt $attempt); trying again in ${delay}s" >&2
  sleep "$delay"
  attempt=$((attempt + 1))
done

# The tag must now name the very image this push sent: the digest the push
# reported, read back from the registry the way the publish job reads it.
pushed=$(grep -oE 'digest: sha256:[0-9a-f]{64}' "$log" | tail -n1 | sed 's/^digest: //')
remote=$(docker buildx imagetools inspect "$target" --format '{{json .Manifest}}' | jq -r .digest)
if [ -z "$pushed" ] || [ "$pushed" != "$remote" ]; then
  echo "::error::$target names ${remote:-nothing} in the registry, not the image pushed (${pushed:-unknown})" >&2
  exit 1
fi
echo "Pushed $target@$pushed after $attempt attempt(s)"
