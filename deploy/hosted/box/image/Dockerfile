# The agent box base image: one container per user with the Switch agent controller, its agent and session hosts, and
# the provider CLIs. Built for linux/arm64 and linux/amd64 by build.sh (stage 1). Dockerfile.controller-update (stage 2)
# then puts the controller package and the entrypoint in, so a controller update never changes anything else.
# Public bases are pinned by digest; CONTROLLER_TGZ is required (the packed switch-agent-controller).
FROM node:24.23.0-trixie-slim@sha256:83079001d4ca6bf276035aa1c7b819b9542fc87a858a4fdc52ccc014bbf92143

ARG CLAUDE_CODE_VERSION=2.1.308
ARG CODEX_VERSION=0.163.0
# OpenCode 1 (`opencode-ai`): the box's browser sign-in and provider gateway are built for it (BOX-MODE.md).
ARG OPENCODE_VERSION=1.19.6
# Cursor's and Google's CLIs ship as release tarballs, not npm packages: pinned by version and checksum.
ARG CURSOR_AGENT_VERSION=2026.12.01-2cce722
ARG CURSOR_AGENT_SHA256_AMD64=c4eb58806b21affc0e84f52501f3429c5acc3c7d9307282e7924f16975396cb6
ARG CURSOR_AGENT_SHA256_ARM64=b0e67e5c4d0c3f21b2d3971be5eec0bb48b8ef8bb1dfd40b88160988c30c4be1
ARG AGY_VERSION=1.5.21-6662629461196800
ARG AGY_SHA512_AMD64=bc704c0539f15dcf6f9b0661a68a2a5c18d63ef5e87061b677200e0c2f44cb93ab8920fd3db609cd54b061559620734955112fdc64900ddaa7c48ad621dc06ae
ARG AGY_SHA512_ARM64=1a8bba2c2a1397b614be1df2101c5dad3f238a56332831ff464079ddafa1e893f6b5a68fb05a0f316e50ae4b5297acba93c1ddef230bcfe1192d23c14c49623d
# The flagged providers Switch Cloud runs, each at the version Switch Console's Install puts on a device (the plugin's
# pin, which a test holds these to): Copilot, Droid, Cline, Qwen Code and Pi from npm, Goose and Junie as release
# archives pinned by version and checksum, Mistral Vibe from PyPI with uv, itself pinned by version and checksum,
# DeepSeek Harness from npm, and Hermes with its own installer at a pinned commit. Kiro stays off Switch Cloud. A box
# offers each only where its server turns `additional_agent_providers` on (the controller's `offeredOnBox`); otherwise
# the CLI is carried but never checked or run.
ARG COPILOT_VERSION=1.0.124
ARG DROID_VERSION=1.30.0
ARG CLINE_VERSION=3.0.76
ARG QWEN_VERSION=0.29.7
ARG PI_VERSION=1.8.0
ARG GOOSE_VERSION=1.62.0
ARG GOOSE_SHA256_AMD64=f161f421c5ccf604b344d750dbeab85fa1b651a2fe6ea6e697f0b7a0762acdb2
ARG GOOSE_SHA256_ARM64=f80b036eab623a0af7f51a56b73b0b3579844317cbec6fd1593b72794789d2f2
# Junie's build number (`junie --version` says 26.12.1), with the checksums its own update feed publishes.
ARG JUNIE_BUILD=4289.3
ARG JUNIE_SHA256_AMD64=018b8d402d7fd63852ca4228133c4929c175f4e577ce9f5c4d52399acc9c9a6b
ARG JUNIE_SHA256_ARM64=426253c1d47211c4ba35ec63e45a19de62114c0111a33a911250fcf82c438463
# Meta's Muse Code standalone Linux binary, pinned by release version and SHA-256 from its release manifest.
ARG MUSE_VERSION=1.4.28-R10562.1
ARG MUSE_SHA256_AMD64=987080744b3928c3dd9b6ad1165632991b089c044609af7daec1efcd303d4202
ARG MUSE_SHA256_ARM64=393b3b966506ea0d6576ac3e7dc0327873d1c1fb2845561033061a631b708246
# Mistral Vibe from PyPI, installed with the uv release Switch Console's Install uses (its pinned install script's),
# taken from uv's GitHub release and checked against the checksums published beside it.
ARG MISTRAL_VIBE_VERSION=3.2.2
ARG UV_VERSION=0.11.26
ARG UV_SHA256_AMD64=6426a73c3837e6e2483ee344cbc00f36394d179afcba6183cb77437e67db4af0
ARG UV_SHA256_ARM64=befa1a59c91e96eb601b0fd9a97c03dd666f17baba644b2b4db9c59a767e387e
# DeepSeek Harness, and the oldest Node its release declares it runs on (the runtime's DSH_MIN_NODE): the image's own
# Node must be that or later, as below it dsh may print nothing and exit 0 for every command.
ARG DSH_VERSION=0.2.2-rc.5
ARG DSH_MIN_NODE=24.9.0
# Hermes v1.0.0: the commit its tag names, as its installer pins a commit, and that commit's installer by checksum.
ARG HERMES_COMMIT=2e0157dd930767521e3f9ed1a7f61a7b59a0576d
ARG HERMES_INSTALL_SHA256=834210f073bf44b46d7831cb909287a5582de9dcad322c76e8fd7a70339faa39
ARG CONTROLLER_TGZ

# Tools agents expect on a dev box, plus tini as PID 1 to reap the detached
# agent and session hosts. No sudo, no compilers beyond what git needs.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tini ca-certificates git gh openssh-client curl jq ripgrep less procps python3 bzip2 unzip \
 && rm -rf /var/lib/apt/lists/*

# Provider CLIs and the controller live under /opt, owned by root and
# read-only to the agents. Nothing installs into a home directory.
ENV NPM_CONFIG_UPDATE_NOTIFIER=false \
    NPM_CONFIG_FUND=false
RUN test -n "${CONTROLLER_TGZ}" || { echo "CONTROLLER_TGZ is required" >&2; exit 1; }
COPY ${CONTROLLER_TGZ} /tmp/controller.tgz
# The saved-pid code reads start times with `ps -o etime=`. Without procps every saved id reads "unknown"
# and each adopt waits out its 60 s. Fail the build if ps is missing or broken.
RUN ps -o etime= -p 1 >/dev/null && echo "ps check ok"
RUN npm install --global --prefix /opt/switch/providers \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" "@openai/codex@${CODEX_VERSION}" \
      "opencode-ai@${OPENCODE_VERSION}" \
 && npm install --global --prefix /opt/switch/controller /tmp/controller.tgz \
 && rm -f /tmp/controller.tgz \
 && npm cache clean --force \
 && /opt/switch/controller/bin/switch-agent-controller --version \
 && /opt/switch/providers/bin/claude --version \
 && /opt/switch/providers/bin/codex --version \
 && HOME=/tmp/check /opt/switch/providers/bin/opencode --version \
 && rm -rf /tmp/check

# Cursor's `agent` (the tarball's own launcher and bundled node) and Google's `agy` (one Go binary), each checked
# against its pinned checksum before it is unpacked. Cursor's installer puts the same tarball under the home and
# links `agent` and `cursor-agent` to its launcher; here it goes under /opt with the other CLIs.
# Nothing under /opt/switch/providers is left writable by group or others. Each such step changes only what is
# (`find -perm /022`): a chmod copies a file from an earlier layer into the new one even when it changes nothing, and
# `chmod -R` over the whole folder made a layer of several GB.
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) cursor_arch=x64; cursor_sha=${CURSOR_AGENT_SHA256_AMD64}; agy_path=linux-x64/cli_linux_x64; agy_sha=${AGY_SHA512_AMD64} ;; \
      arm64) cursor_arch=arm64; cursor_sha=${CURSOR_AGENT_SHA256_ARM64}; agy_path=linux-arm/cli_linux_arm64; agy_sha=${AGY_SHA512_ARM64} ;; \
      *) echo "no Cursor or agy build for $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    p=/opt/switch/providers; cursor=$p/cursor-agent/${CURSOR_AGENT_VERSION}; \
    curl -fsSL -o /tmp/cursor.tgz "https://downloads.cursor.com/lab/${CURSOR_AGENT_VERSION}/linux/${cursor_arch}/agent-cli-package.tar.gz"; \
    echo "${cursor_sha}  /tmp/cursor.tgz" | sha256sum -c -; \
    mkdir -p "$cursor"; tar -xzf /tmp/cursor.tgz --strip-components=1 --no-same-owner -C "$cursor"; \
    ln -s "../cursor-agent/${CURSOR_AGENT_VERSION}/cursor-agent" "$p/bin/agent"; \
    ln -s "../cursor-agent/${CURSOR_AGENT_VERSION}/cursor-agent" "$p/bin/cursor-agent"; \
    curl -fsSL -o /tmp/agy.tgz "https://storage.googleapis.com/antigravity-public/antigravity-cli/${AGY_VERSION}/${agy_path}.tar.gz"; \
    echo "${agy_sha}  /tmp/agy.tgz" | sha512sum -c -; \
    tar -xzf /tmp/agy.tgz --no-same-owner -C /tmp antigravity; \
    install -m 0755 /tmp/antigravity "$p/bin/agy"; \
    rm -f /tmp/cursor.tgz /tmp/agy.tgz /tmp/antigravity; \
    find "$p" -perm /022 ! -type l -exec chmod go-w {} +; \
    HOME=/tmp/check "$p/bin/agent" --version; \
    HOME=/tmp/check AGY_CLI_DISABLE_AUTO_UPDATE=true "$p/bin/agy" --version; \
    rm -rf /tmp/check

# The flagged providers' CLIs, in their own layer after the GA five's. npm keeps each package's licence beside it
# (Copilot's licence allows it to be redistributed unmodified as part of a service, with that licence kept). Each
# runs `--version` with its self-update off and a throwaway home, so the build never writes into one.
RUN npm install --global --prefix /opt/switch/providers --include=optional \
      "@github/copilot@${COPILOT_VERSION}" "@factory/cli@${DROID_VERSION}" "cline@${CLINE_VERSION}" \
      "@qwen-code/qwen-code@${QWEN_VERSION}" \
 && npm install --global --prefix /opt/switch/providers --ignore-scripts "@earendil-works/pi-coding-agent@${PI_VERSION}" \
 && npm cache clean --force \
 && export HOME=/tmp/check COPILOT_AUTO_UPDATE=false FACTORY_DROID_AUTO_UPDATE_ENABLED=false \
      CLINE_NO_AUTO_UPDATE=1 QWEN_CODE_SKIP_UPDATE_CHECK_ONCE=true PI_SKIP_VERSION_CHECK=1 \
 && /opt/switch/providers/bin/copilot --version \
 && /opt/switch/providers/bin/droid --version \
 && /opt/switch/providers/bin/cline --version \
 && /opt/switch/providers/bin/qwen --version \
 && /opt/switch/providers/bin/pi --version \
 && rm -rf /tmp/check /tmp/node-compile-cache

# DeepSeek Harness (`dsh`), with the install scripts of the packages it needs them run for (its process helper,
# node-pty, koffi and two more), as Switch Console's Install allows them (the plugin's DSH_ALLOW_SCRIPTS), and checked
# first against the Node it runs on.
RUN node -e 'const v = (s) => s.split(".").map(Number).reduce((t, n) => t * 1000 + n, 0); \
      if (v(process.versions.node) < v(process.argv[1])) { console.error(`dsh needs Node ${process.argv[1]} or later, not ${process.versions.node}`); process.exit(1); }' \
      "${DSH_MIN_NODE}" \
 && npm install --global --prefix /opt/switch/providers \
      --allow-scripts=@deepseek-ai/dsh-subprocess-local,koffi,node-pty,@google/genai,protobufjs \
      "@deepseek-ai/dsh@${DSH_VERSION}" \
 && npm cache clean --force \
 && HOME=/tmp/check DSH_TELEMETRY_DISABLED=1 /opt/switch/providers/bin/dsh --version \
 && rm -rf /tmp/check /tmp/node-compile-cache

# Goose (one Rust binary) and Junie (a launcher with its own Java runtime), each checked against its pinned checksum
# before it is unpacked. Junie's installer keeps builds under the home and a shim that applies its updates; here the
# build goes under /opt and `junie` is its own launcher, so nothing can update it in place.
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
    printf '%s\n' '#!/bin/sh' \
      '# Junie keeps its state in JUNIE_HOME, else under the home /etc/passwd names rather than $HOME, which on a split' \
      "# box is not the agents' home. So it is the agents' home here, unless a session says otherwise." \
      'export JUNIE_HOME="${JUNIE_HOME:-$HOME/.junie}"' \
      "exec $junie/bin/junie \"\$@\"" > "$p/bin/junie"; \
    chmod 0755 "$p/bin/junie"; \
    rm -rf /tmp/goose.tbz2 /tmp/goose /tmp/junie.zip /tmp/junie; \
    chown -R 0:0 "$junie"; find "$p" -perm /022 ! -type l -exec chmod go-w {} +; \
    HOME=/tmp/check "$p/bin/goose" --version; \
    HOME=/tmp/check JUNIE_SKIP_UPDATE_CHECK=1 "$p/bin/junie" --version; \
    rm -rf /tmp/check /tmp/hsperfdata_root /root/.junie

# Meta's Muse Code standalone binary, verified by SHA-256 from its release manifest and installed directly under /opt
# (without the self-updating shell launcher).
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) muse_file=muse-x86-linux; muse_sha=${MUSE_SHA256_AMD64} ;; \
      arm64) muse_file=muse-aarch64-linux; muse_sha=${MUSE_SHA256_ARM64} ;; \
      *) echo "no Muse Code build for $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    p=/opt/switch/providers; \
    curl -fsSL -H "User-Agent: muse-code/launcher-4" -o /tmp/muse \
      "https://lookaside.facebook.com/lookaside/muse/download/?channel=muse&version=${MUSE_VERSION}&file=${muse_file}"; \
    echo "${muse_sha}  /tmp/muse" | sha256sum -c -; \
    install -m 0755 /tmp/muse "$p/bin/muse"; \
    rm -f /tmp/muse; \
    find "$p" -perm /022 ! -type l -exec chmod go-w {} +; \
    HOME=/tmp/check MUSE_NO_AUTO_UPDATE=1 "$p/bin/muse" --version; \
    rm -rf /tmp/check

# Mistral Vibe (`vibe-acp`, with `vibe` beside it for its sign-in check), as `uv tool install` puts it on a device, but
# under /opt and on the image's own Python 3 (Vibe needs 3.12 or later). uv is used for the install only and not kept.
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) uv_arch=x86_64; uv_sha=${UV_SHA256_AMD64} ;; \
      arm64) uv_arch=aarch64; uv_sha=${UV_SHA256_ARM64} ;; \
      *) echo "no uv build for $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    p=/opt/switch/providers; \
    curl -fsSL -o /tmp/uv.tgz "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${uv_arch}-unknown-linux-gnu.tar.gz"; \
    echo "${uv_sha}  /tmp/uv.tgz" | sha256sum -c -; \
    mkdir -p /tmp/uv; tar -xzf /tmp/uv.tgz --strip-components=1 --no-same-owner -C /tmp/uv; \
    UV_NO_CONFIG=1 UV_PYTHON_DOWNLOADS=never UV_CACHE_DIR=/tmp/uv-cache UV_TOOL_DIR=$p/uv-tools UV_TOOL_BIN_DIR=$p/bin \
      /tmp/uv/uv tool install --python /usr/bin/python3 "mistral-vibe==${MISTRAL_VIBE_VERSION}"; \
    rm -rf /tmp/uv /tmp/uv.tgz /tmp/uv-cache; \
    chmod -R go-w "$p/uv-tools"; \
    HOME=/tmp/check VIBE_ENABLE_UPDATE_CHECKS=false VIBE_ENABLE_AUTO_UPDATE=false VIBE_ENABLE_TELEMETRY=false \
      "$p/bin/vibe-acp" --version; \
    rm -rf /tmp/check

# Hermes Agent, with Nous Research's installer at the pinned commit: it checks out that commit and prepares its Python,
# tools and dependency environment by its own lockfiles (with the Anthropic and Bedrock extras, which it would otherwise
# install at first use), under /opt rather than a home. `hermes` runs that environment directly, with Hermes' install
# state named per Hermes home (HERMES_INSTALL_STATE_DIR), so a home of an agent's own never makes Hermes build another
# environment there, and the version is stamped as its packagers do. What only an install or an update needs (the git
# history, the TUI's and the desktop's node modules, caches, ffmpeg and the node and pnpm it builds them with) is left
# out, and the build's own home with it.
RUN set -eu; \
    p=/opt/switch/providers; h=$p/hermes; mkdir -p "$h"; \
    curl -fsSL -o /tmp/hermes-install.sh "https://raw.githubusercontent.com/NousResearch/hermes-agent/${HERMES_COMMIT}/scripts/install.sh"; \
    echo "${HERMES_INSTALL_SHA256}  /tmp/hermes-install.sh" | sha256sum -c -; \
    export HOME=/tmp/hermes-build UV_NO_CONFIG=1; \
    bash /tmp/hermes-install.sh --non-interactive --no-gateway-service --skip-browser --skip-computer-use \
      --commit "${HERMES_COMMIT}" --dir "$h/app" --hermes-home "$h/home" >/tmp/hermes-install.log 2>&1 \
      || { tail -n 80 /tmp/hermes-install.log; exit 1; }; \
    HERMES_HOME="$h/home" "$h/app/.hermes/bin/hermes" pm install --extra anthropic --extra bedrock >/tmp/hermes-pm.log 2>&1 \
      || { tail -n 80 /tmp/hermes-pm.log; exit 1; }; \
    venv=$(python3 -c 'import glob, json, sys; [f] = glob.glob(sys.argv[1] + "/home/installs/*/facts.json"); print(json.load(open(f))["packages"]["venv"]["environment"])' "$h"); \
    for env in "$h"/home/installs/*/environments/*; do [ "$env/venv" = "$venv" ] || rm -rf "$env"; done; \
    "$venv/bin/python" -c 'import anthropic, boto3'; \
    (cd "$h/app" && "$venv/bin/python" scripts/write_install_stamp.py --output install-stamp.json --commit "${HERMES_COMMIT}" \
      --base-version 1.0.0 --distance 0 --source ci --distribution docker --update-mechanism external); \
    rm -rf "$h/app/.git" "$h/app/tests" "$h/app/node_modules" "$h/app/website" \
      "$h"/home/tools/ffmpeg-* "$h"/home/tools/pnpm-* "$h"/home/tools/node-* "$h"/home/tools/npm-*; \
    for entry in "$h"/home/* "$h"/home/.[!.]*; do \
      case "$(basename "$entry")" in installs|tools) ;; *) rm -rf "$entry" ;; esac; \
    done; \
    printf '%s\n' '#!/bin/sh' \
      "# Hermes ${HERMES_COMMIT} on the environment its installer prepared, never one of a Hermes home's own." \
      'home="${HERMES_HOME:-$HOME/.hermes}"' \
      'export HERMES_INSTALL_STATE_DIR="${HERMES_INSTALL_STATE_DIR:-$home/.install-state}"' \
      'mkdir -p "$HERMES_INSTALL_STATE_DIR"' \
      "export PYTHONPATH=\"$h/app\${PYTHONPATH:+:\$PYTHONPATH}\"" \
      "exec $venv/bin/python -m hermes_cli.main \"\$@\"" > "$p/bin/hermes"; \
    chmod 0755 "$p/bin/hermes"; \
    rm -rf /tmp/hermes-build /tmp/hermes-install.sh /tmp/hermes-install.log /tmp/hermes-pm.log; \
    chown -R 0:0 "$h"; chmod -R a+rX,go-w "$h"; \
    test "$(HOME=/tmp/check "$p/bin/hermes" acp --version)" = 1.0.0; \
    rm -rf /tmp/check

# No setuid or setgid file anywhere in the image: agents run as uid 2000 with privilege escalation off, so nothing
# needs one, and this keeps that true if a pod setting ever changes. The list is printed before the bits are removed.
# `find` runs with its errors visible and its exit code checked, so an unreadable tree fails the build rather than
# passing as empty, and /bin/su (setuid in Debian's base) is checked directly, so the step proves it really looked.
RUN set -e; \
    find / -xdev -perm /6000 -type f > /tmp/setid.txt; \
    echo "setuid/setgid files before stripping:"; cat /tmp/setid.txt; \
    xargs -r chmod u-s,g-s < /tmp/setid.txt; \
    find / -xdev -perm /6000 -type f > /tmp/setid-left.txt; \
    if [ -s /tmp/setid-left.txt ]; then echo "setuid/setgid files left:" >&2; cat /tmp/setid-left.txt >&2; exit 1; fi; \
    if [ -e /bin/su ] && { [ -u /bin/su ] || [ -g /bin/su ]; }; then echo "/bin/su still setuid or setgid" >&2; exit 1; fi; \
    rm -f /tmp/setid.txt /tmp/setid-left.txt; \
    echo "no setuid/setgid files in the image"

# One unprivileged user for the controller and its agents. Per-agent
# users inside the pod would be a later step (they need CAP_SETUID for the
# controller only). Fixed ids so the volume's files keep their owner.
RUN groupadd --gid 2000 switch \
 && useradd --uid 2000 --gid 2000 --home-dir /data/home --no-create-home \
      --shell /usr/sbin/nologin --comment "Switch agents" switch

COPY --chown=0:0 --chmod=0755 entrypoint.sh /usr/local/bin/switch-box
COPY --chown=0:0 --chmod=0644 switch-session-path.sh /etc/profile.d/switch-session-path.sh
# The box marker: the controller and agent host run in box mode only with it (and the controller only with --box
# too, which the entrypoint passes). Root-owned, read-only, on a root filesystem every box container mounts
# read-only, so nothing in a box can remove it.
RUN mkdir -p /etc/switch && printf 'hosted agents box\n' > /etc/switch/box \
 && chown 0:0 /etc/switch/box && chmod 0444 /etc/switch/box

# Each flagged provider's own update check is off, as its runtime's `selfUpdateOffEnv` turns it off for sessions too,
# and Goose keeps its keys out of an OS keyring, which a box has none of. Mistral Vibe's telemetry, and with it the
# crash reports it sends Mistral's Sentry, is off, as its sessions have it, and so is DeepSeek Harness's.
# OpenCode's own free backend (OpenCode Zen) is off: a box's egress doesn't reach it, and OpenCode's sign-in check would
# read signed in with no login at all, so the box would never take up the ChatGPT sign-in Switch gives it.
# Qwen Code runs on the Qwen subscription sign-in the box keeps in the agents' home where it is given no model provider
# key (SWITCH_QWEN_KEPT_SUBSCRIPTION: its sessions then pass `--auth-type qwen-subscription`, `qwen-acp.ts`).
ENV PATH=/opt/switch/controller/bin:/opt/switch/providers/bin:/usr/local/bin:/usr/bin:/bin \
    HOME=/data/home \
    SWITCH_CONTROLLER_DATA_DIR=/data/controller \
    SWITCH_SESSION_PARK_AFTER_MS=900000 \
    DISABLE_AUTOUPDATER=1 \
    OPENCODE_DISABLE_AUTOUPDATE=1 \
    OPENCODE_CONFIG_CONTENT='{"disabled_providers":["opencode"]}' \
    AGY_CLI_DISABLE_AUTO_UPDATE=true \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    COPILOT_AUTO_UPDATE=false \
    FACTORY_DROID_AUTO_UPDATE_ENABLED=false \
    CLINE_NO_AUTO_UPDATE=1 \
    QWEN_CODE_SKIP_UPDATE_CHECK_ONCE=true \
    QWEN_USAGE_STATISTICS_ENABLED=false \
    SWITCH_QWEN_KEPT_SUBSCRIPTION=1 \
    PI_SKIP_VERSION_CHECK=1 \
    JUNIE_SKIP_UPDATE_CHECK=1 \
    GOOSE_DISABLE_KEYRING=1 \
    MUSE_NO_AUTO_UPDATE=1 \
    VIBE_ENABLE_UPDATE_CHECKS=false \
    VIBE_ENABLE_AUTO_UPDATE=false \
    VIBE_ENABLE_TELEMETRY=false \
    DSH_TELEMETRY_DISABLED=1

USER 2000:2000
# Not /data/home: the runtime would create it as root inside the user's
# volume before the entrypoint runs. The entrypoint makes it and cds there.
WORKDIR /
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/usr/local/bin/switch-box"]
