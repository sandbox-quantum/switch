#!/usr/bin/env bash
# SPIKE-1 phase A, step 2: can a standard controller, installed by hand the way
# Console is to install it on an SSH host, enroll and then update itself to a
# newer signed release when the server names one?
#
# Scratch tooling, not product code. Runs on the sandbox VM against a sandbox
# (switch-sandbox skill) built from work/controller-selfupdate, and a throwaway
# systemd container (./Dockerfile) sharing the sandbox desktop's network, so the
# controller reaches the server at http://localhost:8000. Every command on the
# "host" runs over SSH as an ordinary user, as Console's would.
#
#   ./proof.sh host            build and start the test host
#   ./proof.sh install [V|F]   install OLD (or release V, or local tgz F) by hand, enroll, install-service
#   ./proof.sh reset           remove the controller from the host
#   ./proof.sh name VER [SHA]  make the server name release VER (SHA overrides its hash)
#   ./proof.sh unname          make the server name no release
#   ./proof.sh watch           follow the controller's version and journal
#   ./proof.sh state           version, unit, releases folder, device row
#   ./proof.sh selfupdate off|on   the device-side switch, through the env file
#   ./proof.sh clean          remove the test host
set -euo pipefail

SBX=${SBX:-selfupdate-opus}
HOST=${HOST:-spike1-host-opus}
STATE=~/dev/switch-sandbox/state/$SBX
HERE=$(cd "$(dirname "$0")" && pwd)
SERVER=http://localhost:8000
SERVER_ID=sandbox   # Console uses the server's id; any fixed name proves the layout
BASE='$HOME/.local/state/switch/agent-controller/server-'$SERVER_ID
REPO=sandbox-quantum/switch

OLD=0.33.4-dev.986.g45cc1e7
NEW=0.33.4-dev.993.gff39bfb
OLDER=0.33.4-dev.976.g701f134

url_of() { echo "https://github.com/$REPO/releases/download/switch-agent-controller-v$1/switch-agent-controller-$1.tgz"; }
sha_of() {
  gh release view "switch-agent-controller-v$1" -R "$REPO" --json assets \
    --jq ".assets[] | select(.name == \"switch-agent-controller-$1.tgz\") | .digest" | sed 's/^sha256://'
}
ts() { date -u +%H:%M:%S.%3N; }
on_host() { docker exec -i "$HOST" ssh -o StrictHostKeyChecking=no -o LogLevel=ERROR -p 2222 tester@localhost "$@"; }

host() {
  docker build -q -t spike1-selfupdate-host "$HERE" >/dev/null
  docker rm -f "$HOST" >/dev/null 2>&1 || true
  # Privileged with its own cgroup namespace: systemd as PID 1 needs it.
  docker run -d --name "$HOST" --privileged --network "container:sbx-$SBX-desktop-1" spike1-selfupdate-host >/dev/null
  until docker exec "$HOST" systemctl is-system-running 2>/dev/null | grep -qE 'running|degraded'; do sleep 1; done
  docker exec "$HOST" bash -c '
    [ -f /root/.ssh/id_ed25519 ] || ssh-keygen -q -t ed25519 -N "" -f /root/.ssh/id_ed25519
    install -d -o tester -g tester -m700 /home/tester/.ssh
    install -o tester -g tester -m600 /root/.ssh/id_ed25519.pub /home/tester/.ssh/authorized_keys'
  on_host 'echo "user manager: $(systemctl --user is-system-running)"; loginctl show-user "$USER" -p Linger; node --version; npm --version'
}

# A one-time code, as Console gets one: the admin's session, no Origin header.
enrollment_code() {
  local email password
  email=$(grep '^GATEWAY_ADMIN_EMAIL=' "$STATE/env" | cut -d= -f2-)
  password=$(grep '^GATEWAY_ADMIN_PASSWORD=' "$STATE/env" | cut -d= -f2-)
  docker exec -i "$HOST" bash -c "
    curl -sf -c /tmp/jar -H 'Content-Type: application/json' \
      -d '{\"email\":\"$email\",\"password\":\"$password\"}' $SERVER/gateway/auth/login >/dev/null
    curl -sf -b /tmp/jar -X POST $SERVER/gateway/management/enrollment-codes" |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["code"])'
}

# install [VERSION | FILE.tgz]: a published release (default OLD), or a
# locally packed build such as a branch build stamped with a scratch version.
install() {
  local what=${1:-$OLD} code tgz version
  code=$(enrollment_code)
  tgz=/tmp/controller.tgz
  docker exec "$HOST" rm -f "$tgz"
  if [ -f "$what" ]; then
    version=$(basename "$what" .tgz); version=${version#switch-agent-controller-}
    docker cp "$what" "$HOST:$tgz"
  else
    version=$what
    docker exec "$HOST" curl -fsSL -o "$tgz" "$(url_of "$version")"
    echo "$(sha_of "$version")  $tgz" | docker exec -i "$HOST" sha256sum -c --quiet
  fi
  docker exec "$HOST" chmod 644 "$tgz"
  echo "$(ts) install $version into $BASE/package-$version"
  # Console's step 5 (install-release, not built yet) would download, check the
  # hash and the signature, then npm install with no scripts. By hand: the same
  # minus the signature check, which the controller's own updater does later.
  on_host bash -s <<EOF
set -euo pipefail
base=$BASE; pkg=\$base/package-$version
mkdir -p "\$base"
npm install --global --ignore-scripts --prefix "\$pkg" "$tgz" >/dev/null 2>&1
cli=\$pkg/lib/node_modules/switch-agent-controller/cli.mjs
echo "installed: \$(node "\$cli" --version)"
echo "\$(date -u +%T) enroll"
node "\$cli" enroll --server $SERVER --code $code --name spike1-ssh-host --data-dir "\$base" | tee "\$base/enroll.out"
placed=\$(sed -n 's/^Data: //p' "\$base/enroll.out")
echo "placed: \$placed"
echo "\$(date -u +%T) install-service"
node "\$cli" install-service --data-dir "\$placed"
EOF
  state
}

# install_release BOOTSTRAP.tgz VERSION [SHA]: Console's steps 4 to 7 of plan
# 2.1 by hand. A bootstrap controller (any build with install-release) runs
# install-release of the published VERSION into <base>/package-VERSION, then
# enroll and install-service run from that package. SHA overrides the hash.
install_release() {
  local bootstrap=$1 version=$2 sha=${3:-} code
  [ -n "$sha" ] || sha=$(sha_of "$version")
  code=$(enrollment_code)
  docker cp "$bootstrap" "$HOST:/tmp/bootstrap.tgz"
  docker exec "$HOST" chmod 644 /tmp/bootstrap.tgz
  on_host bash -s <<EOF
set -euo pipefail
base=$BASE; boot=\$(mktemp -d)
npm install --global --ignore-scripts --prefix "\$boot" /tmp/bootstrap.tgz >/dev/null 2>&1
echo "\$(date -u +%T.%3N) install-release $version"
cli=\$(node "\$boot/lib/node_modules/switch-agent-controller/cli.mjs" install-release \
  --prefix "\$base/package-$version" --version $version --url "$(url_of "$version")" --sha256 $sha)
echo "\$(date -u +%T.%3N) printed: \$cli"
rm -rf "\$boot"
node "\$cli" enroll --server $SERVER --code $code --name spike1-ssh-host --data-dir "\$base" | tee "\$base/enroll.out" | grep -E '^(Enrolled|Data):'
placed=\$(sed -n 's/^Data: //p' "\$base/enroll.out")
node "\$cli" install-service --data-dir "\$placed"
echo "\$(date -u +%T.%3N) service installed"
EOF
  state
}

# Removes the controller from the host (service, releases, data folder), to install afresh.
reset() {
  on_host bash -s <<EOF
base=$BASE
placed=\$(sed -n 's/^Data: //p' "\$base/enroll.out" 2>/dev/null)
cli=\$placed/releases/current/lib/node_modules/switch-agent-controller/cli.mjs
[ -n "\$placed" ] && [ -f "\$cli" ] && node "\$cli" uninstall-service --data-dir "\$placed"
for unit in \$(systemctl --user list-unit-files --plain --no-legend 'switch-agent-controller-*' | awk '{print \$1}'); do
  systemctl --user disable --now "\$unit"; rm -f ~/.config/systemd/user/"\$unit"
done
systemctl --user daemon-reload; systemctl --user reset-failed
rm -rf "\$base"
EOF
}

# Sets the release in the sandbox's env file and recreates the desktop so
# switch-core reads it. Recreating the desktop restarts the test host's
# network namespace too, so the host is restarted on the new one.
set_release() {
  local file=$STATE/env
  sed -i '/^CONTROLLER_RELEASE_/d' "$file"
  if [ $# -gt 0 ]; then
    printf 'CONTROLLER_RELEASE_VERSION=%s\nCONTROLLER_RELEASE_URL=%s\nCONTROLLER_RELEASE_SHA256=%s\n' "$1" "$2" "$3" >>"$file"
  fi
  # Restart switch-core in place: the desktop's env comes from env_file at
  # container start, so pass the release to the process instead.
  docker exec "sbx-$SBX-desktop-1" bash -c "
    cat > /tmp/controller-release.env <<'EOT'
$(grep '^CONTROLLER_RELEASE_' "$file" | sed 's/^/export /')
EOT
    grep -q controller-release.env /opt/sandbox/run-switch-core.sh ||
      sed -i 's|^exec uv run|[ -f /tmp/controller-release.env ] \&\& . /tmp/controller-release.env\nexec uv run|' /opt/sandbox/run-switch-core.sh
    supervisorctl restart switch-core >/dev/null"
  echo "$(ts) switch-core restarting with: $(grep '^CONTROLLER_RELEASE_VERSION' "$file" || echo 'no release')"
  until docker exec "$HOST" curl -sf -o /dev/null "$SERVER/health"; do sleep 1; done
  echo "$(ts) switch-core up"
}

name() {
  local version=$1 sha=${2:-}
  [ -n "$sha" ] || sha=$(sha_of "$version")
  set_release "$version" "$(url_of "$version")" "$sha"
}

unname() { set_release; }

state() {
  on_host bash -s <<EOF
base=$BASE
placed=\$(sed -n 's/^Data: //p' "\$base/enroll.out" 2>/dev/null)
unit=\$(systemctl --user list-units --plain --no-legend 'switch-agent-controller-*' | awk '{print \$1}' | head -1)
echo "unit: \$unit \$(systemctl --user is-active "\$unit") since \$(systemctl --user show "\$unit" -p ActiveEnterTimestamp --value)"
echo "ExecStart: \$(systemctl --user show "\$unit" -p ExecStart --value | sed 's/.*argv\[\]=//; s/ ;.*//')"
echo "current -> \$(readlink "\$placed/releases/current")"
echo "releases: \$(ls "\$placed/releases" | tr '\n' ' ')"
echo "running: \$(node "\$placed/releases/current/lib/node_modules/switch-agent-controller/cli.mjs" --version)"
ls "\$placed"/releases/*/ 2>/dev/null | grep -c tgz | sed 's/^/stray tgz: /'
find "\$placed" -name '*.tgz' 2>/dev/null | sed 's/^/tgz: /'
EOF
  device_row
  devices
}

device_row() {
  docker exec "sbx-$SBX-desktop-1" bash -c \
    'PGPASSWORD=$DB_OWNER_PASSWORD psql -h postgres -U $DB_OWNER_USER -d $DB_NAME -tAc "select name, version, status->'"'"'controller'"'"'->>'"'"'updated_by'"'"' as updated_by, status->'"'"'update'"'"' as update_report, last_seen_at from agent_controllers order by created_at desc limit 3"' 2>&1 || true
}

# The device as the owner's device list shows it (the API Console and the web read).
devices() {
  enrollment_code >/dev/null   # signs the admin in; the cookie jar is reused
  docker exec "$HOST" curl -sf -b /tmp/jar "$SERVER/gateway/management/controllers" |
    python3 -c 'import json,sys
d=json.load(sys.stdin); d=d.get("controllers", d) if isinstance(d, dict) else d
for c in d: print({k: c.get(k) for k in ("name","state","version","updated_by","release","controller_release","update") if k in c})'
}

watch() {
  on_host 'journalctl --user -f -o short-iso-precise -u "switch-agent-controller-*"'
}

# The device-side off switch, as the machine's owner would set it: the
# service's env file with SWITCH_CONTROLLER_SELF_UPDATE=off, by re-running
# install-service from the release it runs. `on` re-runs it without one.
selfupdate() {
  local mode=$1
  on_host bash -s <<EOF
set -euo pipefail
base=$BASE
placed=\$(sed -n 's/^Data: //p' "\$base/enroll.out")
cli=\$placed/releases/current/lib/node_modules/switch-agent-controller/cli.mjs
if [ "$mode" = off ]; then
  echo SWITCH_CONTROLLER_SELF_UPDATE=off > "\$base/controller.env"
  node "\$cli" install-service --data-dir "\$placed" --env-file "\$base/controller.env"
else
  rm -f "\$base/controller.env"
  node "\$cli" install-service --data-dir "\$placed"
fi
EOF
}

clean() { docker rm -f "$HOST"; }

"${@:-state}"
