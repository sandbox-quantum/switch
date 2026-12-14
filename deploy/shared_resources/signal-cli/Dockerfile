# syntax=docker/dockerfile:1
# switch-signal-cli: the Signal daemon switch-core's Signal bridge talks to.
# signal-cli (the GraalVM native build, unmodified) runs its multi-account HTTP
# daemon on 127.0.0.1:7583, and Caddy in front of it on :8080 requires
# `Authorization: Bearer $SIGNAL_CLI_TOKEN` on everything but /healthz. One
# image, so one digest pins both.
#
# Run it with SIGNAL_CLI_TOKEN (32+ characters, switch-core's
# SIGNAL_DAEMON_SECRET) and a writable volume at /var/lib/signal-cli, which
# holds every linked account's keys. The root filesystem can be read-only
# with /tmp writable. linux/amd64 only: the native build is x86_64, and needs
# an x86-64-v3 CPU (AVX2), which Rosetta's emulation on Apple silicon does not
# offer (QEMU's does).
#
# Licences: signal-cli is GPL-3.0, the libsignal compiled into it AGPL-3.0,
# Caddy Apache-2.0. Their texts, and SOURCES naming the exact source of each,
# are under /usr/share/licenses.
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS fetch

ARG SIGNAL_CLI_VERSION=0.14.11
ARG SIGNAL_CLI_SHA256=ec27e647a24fc308fa538bdedc5e47bb3029d4736993f3a067e5ffa3b834310a
# The release signing key of signal-cli's maintainer (AsamK), whose public half
# is signal-cli-signing-key.asc: the key on the maintainer's GitHub account,
# which also signs the release tags.
ARG SIGNAL_CLI_SIGNER=FA10826A74907F9EC6BBB7FC2BA2CD21B5B09570
ARG CADDY_VERSION=2.11.9
ARG CADDY_SHA256=5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gpg gpgv \
 && rm -rf /var/lib/apt/lists/*

COPY signal-cli-signing-key.asc /tmp/signal-cli-signing-key.asc
# Checked against its pinned checksum and against the maintainer's signature
# before anything is unpacked.
RUN set -eu; \
    cd /tmp; \
    base="https://github.com/AsamK/signal-cli/releases/download/v${SIGNAL_CLI_VERSION}"; \
    tarball="signal-cli-${SIGNAL_CLI_VERSION}-Linux-native.tar.gz"; \
    curl -fsSL -o "$tarball" "$base/$tarball"; \
    curl -fsSL -o "$tarball.asc" "$base/$tarball.asc"; \
    echo "${SIGNAL_CLI_SHA256}  $tarball" | sha256sum -c -; \
    export GNUPGHOME=/tmp/gnupg; \
    install -d -m 0700 "$GNUPGHOME"; \
    gpg --batch --show-keys --with-colons /tmp/signal-cli-signing-key.asc \
      | grep -m1 '^fpr:' | grep -qx "fpr:::::::::${SIGNAL_CLI_SIGNER}:"; \
    gpg --batch --dearmor -o /tmp/signal-cli-signing-key.gpg /tmp/signal-cli-signing-key.asc; \
    gpgv --keyring /tmp/signal-cli-signing-key.gpg --status-fd 1 "$tarball.asc" "$tarball" > verify.status; \
    grep -Eq "^\[GNUPG:\] VALIDSIG .* ${SIGNAL_CLI_SIGNER}\$" verify.status; \
    mkdir -p /out; \
    tar -xzf "$tarball" --no-same-owner -C /out signal-cli; \
    caddy="caddy_${CADDY_VERSION}_linux_amd64.tar.gz"; \
    curl -fsSL -o "$caddy" "https://github.com/caddyserver/caddy/releases/download/v${CADDY_VERSION}/$caddy"; \
    echo "${CADDY_SHA256}  $caddy" | sha256sum -c -; \
    mkdir -p /tmp/caddy; \
    tar -xzf "$caddy" --no-same-owner -C /tmp/caddy caddy LICENSE; \
    install -m 0755 /tmp/caddy/caddy /out/caddy; \
    install -m 0644 /tmp/caddy/LICENSE /out/caddy-LICENSE; \
    chmod 0755 /out/signal-cli

FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

ARG SWITCH_GIT_COMMIT=""
ARG SWITCH_GIT_REPOSITORY_URL=""
LABEL org.opencontainers.image.title="switch-signal-cli" \
      org.opencontainers.image.description="signal-cli 0.14.11 (unmodified, GraalVM native build) behind a bearer-token proxy, for Switch's Signal bridge" \
      org.opencontainers.image.licenses="GPL-3.0-only AND AGPL-3.0-only AND Apache-2.0" \
      org.opencontainers.image.source="${SWITCH_GIT_REPOSITORY_URL}" \
      org.opencontainers.image.revision="${SWITCH_GIT_COMMIT}"

# tini as PID 1, so the entrypoint's children are reaped and signals reach it.
# The daemon runs as a user of its own, and owns only its data directory.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 signal \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
      --shell /usr/sbin/nologin signal \
 && install -d -o 10001 -g 10001 -m 0700 /var/lib/signal-cli

COPY --from=fetch /out/signal-cli /out/caddy /usr/local/bin/
COPY --from=fetch /out/caddy-LICENSE /usr/share/licenses/caddy/LICENSE
COPY licenses/signal-cli-GPL-3.0.txt /usr/share/licenses/signal-cli/GPL-3.0.txt
COPY licenses/libsignal-AGPL-3.0.txt /usr/share/licenses/libsignal/AGPL-3.0.txt
COPY SOURCES /usr/share/licenses/SOURCES
COPY Caddyfile /etc/caddy/Caddyfile
COPY --chmod=0755 entrypoint.sh /usr/local/bin/signal-daemon

# Nothing writes outside /var/lib/signal-cli but the two programs' scratch
# files, which go to /tmp.
ENV HOME=/tmp \
    XDG_CONFIG_HOME=/tmp/.config \
    XDG_DATA_HOME=/tmp/.local/share
USER 10001:10001
WORKDIR /var/lib/signal-cli
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/signal-daemon"]
