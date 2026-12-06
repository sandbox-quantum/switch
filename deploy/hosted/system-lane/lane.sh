#!/usr/bin/env bash
# The hosted system lane: a kind cluster running Core (in a pod, behind TLS), the box operator, the box scaler,
# the reaper, the remover and egress-lists from their real images, on the RBAC the cluster contract records, with
# a stub box image whose controller enrols and reports an idle box. Fully local.
#
#   ./lane.sh up        # make (or refresh) the cluster, build and push the images, apply, wait
#   ./lane.sh down      # delete the cluster and the registry
#   ./lane.sh state     # print the state directory (tokens, CA, images.json)
#   ./lane.sh check     # the history check (properties/history/hosted.py) on what the lane holds now
#
# A run: `./lane.sh up`, `python3 drive.py "$(./lane.sh state)" people`, `./lane.sh check`.
#
# The cluster is `kind-switch-system-lane`. Every kubectl call names that context, and the script refuses one
# that points anywhere but this machine.
#
# Needs: kind (v0.24+), kubectl, docker, uv (Core's environment generates the manifests).
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../../.." && pwd)
cluster=switch-system-lane
context="kind-$cluster"
registry=switch-lane-registry
registry_port=5001
# Images are named by this host in the cluster: the box operator accepts only `host/path@sha256:…`, no port.
registry_host=lane.registry
state=${SWITCH_LANE_STATE:-$HOME/.cache/switch-system-lane}
registry_image=registry@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373
nginx_image=nginx@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10
postgres_image=postgres:16-alpine@sha256:81e77a4833487b8132fe4b00bedd39dc3f74b8641e387f19312a48f7de218c2e
squid_image=ubuntu/squid@sha256:c9f5212b147a766529c7b026e2bebed37b998d33d0066b658596af5eba7cc65c
zone=xx-lane-1a

say() { printf '%s lane: %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }
fail() { say "FAIL: $*"; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || fail "needs $1 on PATH"; }
kctl() { kubectl --context "$context" "$@"; }

local_only() {
  local server
  server=$(kubectl config view -o jsonpath="{.clusters[?(@.name==\"$context\")].cluster.server}")
  case "$server" in
    https://127.0.0.1:*|https://localhost:*) ;;
    *) fail "context $context points at '$server', not a local cluster: refused" ;;
  esac
}

push() { # local-tag name -> prints lane.registry/switch-lane/name@sha256:...
  local tag="localhost:$registry_port/switch-lane/$2:dev" digest
  docker tag "$1" "$tag"
  docker push -q "$tag" >/dev/null
  digest=$(docker inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$tag" \
    | grep "^localhost:$registry_port/switch-lane/$2@" | head -1 | cut -d@ -f2)
  [ -n "$digest" ] || fail "no digest for $tag"
  echo "$registry_host/switch-lane/$2@$digest"
}

up() {
  need kind; need kubectl; need docker; need uv
  if [ -z "$(docker ps -q -f "name=^${registry}$")" ]; then
    docker rm -f "$registry" >/dev/null 2>&1 || true
    say "registry on 127.0.0.1:$registry_port"
    docker run -d --restart=always --name "$registry" -p "127.0.0.1:$registry_port:5000" "$registry_image" >/dev/null
  fi
  if ! kind get clusters 2>/dev/null | grep -qx "$cluster"; then
    say "creating kind cluster $cluster"
    kind create cluster --name "$cluster" --wait 120s --config - <<YAML
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
containerdConfigPatches:
  - |-
    [plugins."io.containerd.grpc.v1.cri".registry]
      config_path = "/etc/containerd/certs.d"
nodes:
  - role: control-plane
    labels:
      switch.dev/pool: agents
      topology.kubernetes.io/zone: $zone
YAML
  fi
  local_only
  docker network connect kind "$registry" >/dev/null 2>&1 || true
  for node in $(kind get nodes --name "$cluster"); do
    docker exec -i "$node" sh -c "mkdir -p /etc/containerd/certs.d/$registry_host && cat > /etc/containerd/certs.d/$registry_host/hosts.toml" <<TOML
server = "http://$registry:5000"
[host."http://$registry:5000"]
  capabilities = ["pull", "resolve"]
TOML
  done

  say "building images"
  docker build -q -f "$repo/deploy/shared_resources/images/Dockerfile.switch" -t switch-lane/core:dev "$repo" >/dev/null
  docker build -q -t switch-lane/controller:dev "$repo/deploy/hosted/controller" >/dev/null
  docker build -q -t switch-lane/stub-box:dev "$here/stub-box" >/dev/null
  mkdir -p "$state"; chmod 700 "$state"
  local core controller stub
  core=$(push switch-lane/core:dev core)
  controller=$(push switch-lane/controller:dev controller)
  stub=$(push switch-lane/stub-box:dev stub-box)
  cat > "$state/images.json" <<JSON
{"core": "$core", "controller": "$controller", "stub_box": "$stub", "nginx": "$nginx_image", "postgres": "$postgres_image", "squid": "$squid_image"}
JSON

  say "applying RBAC and workloads"
  python3 -I "$here/lane_rbac.py" | kctl apply -f - >/dev/null
  uv run --quiet --project "$repo/core" python -I "$here/manifests.py" "$state" apply | kctl apply -f - >/dev/null
  uv run --quiet --project "$repo/core" python -I "$here/manifests.py" "$state" seed \
    | kctl create -f - 2>&1 | grep -v AlreadyExists >&2 || true
  kctl -n switch-core rollout restart deployment/switch-core >/dev/null
  kctl -n switch-hosted rollout restart deployment >/dev/null
  kctl -n egress-lists rollout restart deployment >/dev/null

  say "waiting for Core"
  kctl -n switch-core rollout status deployment/postgres --timeout=180s >/dev/null
  kctl -n switch-core rollout status deployment/switch-core --timeout=600s >/dev/null \
    || { kctl -n switch-core logs deployment/switch-core -c core --tail=60 >&2; fail "Core didn't become ready"; }
  for d in switch-box-operator switch-hosted-controller switch-hosted-reaper switch-hosted-remover; do
    kctl -n switch-hosted rollout status "deployment/$d" --timeout=180s >/dev/null \
      || { kctl -n switch-hosted logs "deployment/$d" --tail=40 >&2; fail "$d didn't start"; }
  done
  kctl -n egress-proxy rollout status deployment/squid --timeout=180s >/dev/null \
    || { kctl -n egress-proxy logs deployment/squid --tail=40 >&2; fail "squid didn't start"; }
  kctl -n egress-lists rollout status deployment/egress-lists --timeout=180s >/dev/null \
    || { kctl -n egress-lists logs deployment/egress-lists --tail=40 >&2; fail "egress-lists didn't start"; }
  say "up: $context, state in $state"
}

check() {
  need kubectl; need uv
  local_only
  kctl get namespaces,secrets,networkpolicies -A -o json > "$state/cluster.json"
  chmod 600 "$state/cluster.json"
  python3 -I -c 'import json,sys; open(sys.argv[2],"wb").write(bytes.fromhex(json.load(open(sys.argv[1]))["keyed_id_key"]))' \
    "$state/secrets.json" "$state/keyed-id.key"
  chmod 600 "$state/keyed-id.key"
  kctl -n switch-core port-forward svc/postgres 15432:5432 >/dev/null 2>&1 &
  local forward=$!
  trap 'kill $forward 2>/dev/null || true' RETURN
  local tries=0
  until python3 -I -c 'import socket; socket.create_connection(("127.0.0.1", 15432), 1)' 2>/dev/null; do
    tries=$((tries + 1)); [ "$tries" -lt 30 ] || fail "the port-forward to Postgres never answered"; sleep 1
  done
  DB_HOST=127.0.0.1 DB_PORT=15432 DB_NAME=switch DB_OWNER_USER=switch_owner \
    DB_OWNER_PASSWORD="$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["db_owner_password"])' "$state/secrets.json")" \
    uv run --quiet --project "$repo/core" python "$repo/properties/history/hosted.py" \
      --cluster "$state/cluster.json" --keyed-id-key "$state/keyed-id.key" --settle-limit-s 600
}

down() {
  need kind
  kind delete cluster --name "$cluster" >/dev/null 2>&1 || true
  docker rm -f "$registry" >/dev/null 2>&1 || true
  rm -rf "$state"
  say "down"
}

case "${1:-}" in
  up) up ;;
  down) down ;;
  state) echo "$state" ;;
  check) check ;;
  *) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
