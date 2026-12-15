#!/usr/bin/env bash
# Install one provider's CLI at the version Switch installs for people (the
# pinned install command in packages/plugins/src/agents/impl/<id>), for the
# scheduled CI lanes: provider-conformance.yml, and the provider lane in
# e2e.yml. CI tests what people get.
#
#   install-pinned-cli.sh <provider id>
#
# Installs for the current user: npm's global prefix (which setup-node owns on
# a runner), uv's tool directory, or ~/.local/bin for the vendors' own scripts.
# Under GitHub Actions, ~/.local/bin is added to the PATH of later steps.
#
# Move a pin here and in the plugin together; record the conformance run on
# the new version in ../README.md.
set -euo pipefail

provider="${1:-}"
LOCAL_BIN="$HOME/.local/bin"
mkdir -p "$LOCAL_BIN"
export PATH="$LOCAL_BIN:$PATH"
[ -n "${GITHUB_PATH:-}" ] && echo "$LOCAL_BIN" >>"$GITHUB_PATH"

case "$provider" in
  copilot)
    binary=copilot version=1.0.124
    npm install -g "@github/copilot@$version" ;;
  pi)
    binary=pi version=1.8.0
    npm install -g --ignore-scripts "@earendil-works/pi-coding-agent@$version" ;;
  droid)
    # The doctor wording the sign-in check reads is droid 1.5.0's.
    binary=droid version=1.30.0
    npm install -g --include=optional "@factory/cli@$version" ;;
  qwen)
    binary=qwen version=0.29.7
    npm install -g "@qwen-code/qwen-code@$version" ;;
  cline)
    binary=cline version=3.0.76
    npm install -g "cline@$version" ;;
  goose)
    binary=goose version=1.62.0
    # The script downloads into the directory it runs in.
    (cd "$(mktemp -d)" && curl -fsSL "https://github.com/aaif-goose/goose/releases/download/v$version/download_cli.sh" \
      | GOOSE_VERSION="v$version" GOOSE_BIN_DIR="$LOCAL_BIN" CONFIGURE=false bash) ;;
  junie)
    binary=junie version=4289.3
    curl -fsSL https://junie.jetbrains.com/install.sh | JUNIE_VERSION="$version" bash ;;
  mistral-vibe)
    binary=vibe-acp version=3.2.2
    uv tool install "mistral-vibe==$version" ;;
  kiro)
    binary=kiro-cli version=3.10.0
    # --force: the script refuses to run without a terminal otherwise. Its
    # background updates are turned off as an install from Switch does.
    curl -fsSL https://cli.kiro.dev/install | bash -s -- --force --no-modify-path --version "$version"
    "$LOCAL_BIN/kiro-cli" settings app.disableAutoupdates true ;;
  deepseek-harness)
    # As the plugin installs it (DSH_INSTALL_VERSION, DSH_ALLOW_SCRIPTS).
    binary=dsh version=0.2.2-rc.5
    npm install -g \
      --allow-scripts=@deepseek-ai/dsh-subprocess-local,koffi,node-pty,@google/genai,protobufjs \
      "@deepseek-ai/dsh@$version" ;;
  hermes)
    # Nous Research's installer pins a commit, not a tag: v1.0.0's, as the
    # plugin installs it (HERMES_COMMIT). It puts `hermes` in ~/.local/bin.
    binary=hermes version=1.0.0
    curl -fsSL https://hermesagent.com/install.sh \
      | bash -s -- --non-interactive --no-gateway-service --commit 2e0157dd930767521e3f9ed1a7f61a7b59a0576d ;;
  muse)
    # Meta's Muse Code standalone Linux binary, pinned by release version and
    # SHA-256 (matching deploy/hosted/box/image/Dockerfile and MUSE_VERSION).
    binary=muse version=1.4.28-R10562.1
    case "$(uname -m)" in
      x86_64) muse_file=muse-x86-linux; muse_sha=987080744b3928c3dd9b6ad1165632991b089c044609af7daec1efcd303d4202 ;;
      aarch64|arm64) muse_file=muse-aarch64-linux; muse_sha=393b3b966506ea0d6576ac3e7dc0327873d1c1fb2845561033061a631b708246 ;;
      *) echo "No Muse Code Linux build for $(uname -m)." >&2; exit 1 ;;
    esac
    tmp="$(mktemp)"
    curl -fsSL -H "User-Agent: muse-code/launcher-4" -o "$tmp" \
      "https://lookaside.facebook.com/lookaside/muse/download/?channel=muse&version=${version}&file=${muse_file}"
    echo "${muse_sha}  ${tmp}" | sha256sum -c -
    install -m 0755 "$tmp" "$LOCAL_BIN/muse"
    rm -f "$tmp" ;;
  *)
    echo "No pinned install for provider '$provider'." >&2
    exit 2 ;;
esac

command -v "$binary" >/dev/null || { echo "$binary is not on the PATH after installing it." >&2; exit 1; }
reported="$("$binary" --version 2>&1 | head -n 1)"
echo "Installed $provider $version: $(command -v "$binary") reports $reported"
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  printf 'binary=%s\nversion=%s\nreported=%s\n' "$binary" "$version" "$reported" >>"$GITHUB_OUTPUT"
fi
