#!/bin/bash
# Runs signal-cli's daemon on 127.0.0.1:7583 and Caddy, the token proxy, on
# :8080 in front of it, and prunes downloaded attachments. Exits non-zero as
# soon as either process stops, so the container restarts rather than serving
# half a daemon.
set -euo pipefail

data=/var/lib/signal-cli
token="${SIGNAL_CLI_TOKEN:-}"

if [ -z "$token" ]; then
  echo "SIGNAL_CLI_TOKEN is not set. It is the bearer token every request to this daemon must carry, and switch-core sends it as SIGNAL_DAEMON_SECRET; without it the daemon would be open to anyone who can reach it. Set it to 32 or more random characters (openssl rand -hex 32)." >&2
  exit 64
fi
if [ "${#token}" -lt 32 ]; then
  echo "SIGNAL_CLI_TOKEN is ${#token} characters; it must be at least 32 (openssl rand -hex 32)." >&2
  exit 64
fi
# RFC 6750's bearer token characters. Also what keeps the token from reading
# as a wildcard (`*`) where Caddy compares it.
if [[ ! "$token" =~ ^[A-Za-z0-9._~+/-]+=*$ ]]; then
  echo "SIGNAL_CLI_TOKEN may hold only letters, digits and . _ ~ + / - (with = only at the end)." >&2
  exit 64
fi
if [ ! -w "$data" ]; then
  echo "$data is not writable by uid $(id -u). Mount a writable volume there: it holds every linked account's keys." >&2
  exit 73
fi
probe=$(mktemp /tmp/exec-probe.XXXXXX) || {
  echo "/tmp is not writable by uid $(id -u). Mount a writable, exec-capable tmpfs or emptyDir there." >&2
  exit 73
}
printf '#!/bin/sh\n' > "$probe"
chmod 0700 "$probe"
if ! "$probe" 2>/dev/null; then
  rm -f "$probe"
  echo "/tmp does not allow executables (it is mounted noexec, as Docker's --tmpfs is by default). libsignal and SQLite unpack their native libraries there at start; mount it with exec (--tmpfs /tmp:exec)." >&2
  exit 78
fi
rm -f "$probe"

prune_attachments() {
  while :; do
    if [ -d "$data/attachments" ]; then
      find "$data/attachments" -type f -mmin +60 -delete \
        || echo "pruning $data/attachments failed; attachments older than an hour may be left" >&2
    fi
    sleep 600
  done
}

# --scrub-log masks phone numbers, ACIs and group ids in signal-cli's log,
# keeping the last two digits or characters of each.
env -u SIGNAL_CLI_TOKEN signal-cli --data-dir "$data" --scrub-log --trust-new-identities always \
  daemon --http 127.0.0.1:7583 --receive-mode on-connection --no-receive-stdout \
  --sse-keepalive-interval 5 --ignore-avatars --ignore-stickers --ignore-stories &
signal_cli=$!
caddy run --config /etc/caddy/Caddyfile --adapter caddyfile &
caddy=$!
prune_attachments &
prune=$!

stopping=
stop() {
  stopping=1
  kill -TERM "$signal_cli" "$caddy" "$prune" 2>/dev/null || true
}
trap stop TERM INT

set +e
wait -n "$signal_cli" "$caddy"
status=$?
if [ -z "$stopping" ]; then
  if ! kill -0 "$signal_cli" 2>/dev/null; then
    echo "signal-cli exited with status $status; stopping the token proxy." >&2
  else
    echo "the token proxy exited with status $status; stopping signal-cli." >&2
  fi
  kill -TERM "$signal_cli" "$caddy" "$prune" 2>/dev/null
fi
wait
if [ -n "$stopping" ]; then
  exit 0
fi
if [ "$status" -eq 0 ]; then
  exit 1
fi
exit "$status"
