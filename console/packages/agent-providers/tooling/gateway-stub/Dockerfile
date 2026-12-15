# The model-provider CLIs a Switch Cloud box runs, at the box image's pins (deploy/hosted/box/image/Dockerfile),
# beside the recording gateway stub, for checking which routes each CLI calls for each model provider. No
# controller: each CLI is run by hand (run.sh), with its self-update off, under `--network none` against the stub.
FROM node:24.23.0-trixie-slim@sha256:83079001d4ca6bf276035aa1c7b819b9542fc87a858a4fdc52ccc014bbf92143

ARG CLAUDE_CODE_VERSION=2.1.308
ARG CLINE_VERSION=3.0.76
ARG QWEN_VERSION=0.29.7
ARG PI_VERSION=1.8.0
ARG GOOSE_VERSION=1.62.0
ARG GOOSE_SHA256_AMD64=f161f421c5ccf604b344d750dbeab85fa1b651a2fe6ea6e697f0b7a0762acdb2
ARG GOOSE_SHA256_ARM64=f80b036eab623a0af7f51a56b73b0b3579844317cbec6fd1593b72794789d2f2
ARG JUNIE_BUILD=4289.3
ARG JUNIE_SHA256_AMD64=018b8d402d7fd63852ca4228133c4929c175f4e577ce9f5c4d52399acc9c9a6b
ARG JUNIE_SHA256_ARM64=426253c1d47211c4ba35ec63e45a19de62114c0111a33a911250fcf82c438463

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl jq procps bzip2 unzip git \
 && rm -rf /var/lib/apt/lists/*

ENV NPM_CONFIG_UPDATE_NOTIFIER=false NPM_CONFIG_FUND=false
RUN npm install --global --prefix /opt/switch/providers --include=optional \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" "cline@${CLINE_VERSION}" \
      "@qwen-code/qwen-code@${QWEN_VERSION}" \
 && npm install --global --prefix /opt/switch/providers --ignore-scripts "@earendil-works/pi-coding-agent@${PI_VERSION}" \
 && npm cache clean --force

RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) goose_arch=x86_64; goose_sha=${GOOSE_SHA256_AMD64}; junie_arch=amd64; junie_sha=${JUNIE_SHA256_AMD64} ;; \
      arm64) goose_arch=aarch64; goose_sha=${GOOSE_SHA256_ARM64}; junie_arch=aarch64; junie_sha=${JUNIE_SHA256_ARM64} ;; \
      *) echo "no Goose or Junie build for $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    p=/opt/switch/providers; junie=$p/junie/${JUNIE_BUILD}; \
    curl -fsSL -o /tmp/goose.tbz2 "https://github.com/aaif-goose/goose/releases/download/v${GOOSE_VERSION}/goose-${goose_arch}-unknown-linux-gnu.tar.bz2"; \
    echo "${goose_sha}  /tmp/goose.tbz2" | sha256sum -c -; \
    tar -xjf /tmp/goose.tbz2 --no-same-owner -C /tmp ./goose; \
    install -m 0755 /tmp/goose "$p/bin/goose"; \
    curl -fsSL -o /tmp/junie.zip "https://github.com/JetBrains/junie/releases/download/${JUNIE_BUILD}/junie-release-${JUNIE_BUILD}-linux-${junie_arch}.zip"; \
    echo "${junie_sha}  /tmp/junie.zip" | sha256sum -c -; \
    mkdir -p /tmp/junie "$junie"; unzip -q /tmp/junie.zip -d /tmp/junie; \
    cp -a /tmp/junie/junie-app/. "$junie/"; \
    printf '%s\n' '#!/bin/sh' 'export JUNIE_HOME="${JUNIE_HOME:-$HOME/.junie}"' "exec $junie/bin/junie \"\$@\"" > "$p/bin/junie"; \
    chmod 0755 "$p/bin/junie"; \
    rm -rf /tmp/goose.tbz2 /tmp/goose /tmp/junie.zip /tmp/junie

# As the box image runs them: every self-update and usage report off, Goose's keys out of a keyring.
ENV PATH=/opt/switch/providers/bin:/usr/local/bin:/usr/bin:/bin \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    CLINE_NO_AUTO_UPDATE=1 \
    QWEN_CODE_SKIP_UPDATE_CHECK_ONCE=true \
    QWEN_USAGE_STATISTICS_ENABLED=false \
    PI_SKIP_VERSION_CHECK=1 \
    JUNIE_SKIP_UPDATE_CHECK=1 \
    GOOSE_DISABLE_KEYRING=1

COPY stub.mjs run-case.sh /opt/gateway-stub/
COPY cases /opt/gateway-stub/cases
RUN chmod 0755 /opt/gateway-stub/run-case.sh
# The base image's unprivileged user; each case gets a fresh HOME of its own.
USER node
WORKDIR /home/node
ENTRYPOINT ["/opt/gateway-stub/run-case.sh"]
