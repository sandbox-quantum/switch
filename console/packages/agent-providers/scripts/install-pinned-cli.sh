#!/usr/bin/env bash
# Install one provider's CLI at the version its conformance run last passed on
# (the "Known provider limits" table in ../README.md), for the scheduled CI
# lanes: provider-conformance.yml, and the provider lane in e2e.yml.
#
#   install-pinned-cli.sh <provider id>
#
# Installs for the current user: npm's global prefix (which setup-node owns on
# a runner), uv's tool directory, or ~/.local/bin for the vendors' own scripts.
# Under GitHub Actions, ~/.local/bin is added to the PATH of later steps.
#
# A pin moves when a conformance run on the newer version is recorded. Where a
# plugin's install command (packages/plugins/src/agents/impl/<id>) names a
# version, it names this one.
set -euo pipefail

provider="${1:-}"
LOCAL_BIN="$HOME/.local/bin"
mkdir -p "$LOCAL_BIN"
export PATH="$LOCAL_BIN:$PATH"
[ -n "${GITHUB_PATH:-}" ] && echo "$LOCAL_BIN" >>"$GITHUB_PATH"

case "$provider" in
  copilot)
    binary=copilot version=1.0.105
    npm install -g "@github/copilot@$version" ;;
  pi)
    binary=pi version=1.5.0
    npm install -g "@earendil-works/pi-coding-agent@$version" ;;
  droid)
    # The doctor wording the sign-in check reads is droid 1.5.0's.
    binary=droid version=1.5.0
    npm install -g --include=optional "@factory/cli@$version" ;;
  qwen)
    binary=qwen version=0.26.1
    npm install -g "@qwen-code/qwen-code@$version" ;;
  cline)
    binary=cline version=3.0.74
    npm install -g "cline@$version" ;;
  goose)
    binary=goose version=1.57.0
    # The script downloads into the directory it runs in.
    (cd "$(mktemp -d)" && curl -fsSL "https://github.com/aaif-goose/goose/releases/download/v$version/download_cli.sh" \
      | GOOSE_VERSION="v$version" GOOSE_BIN_DIR="$LOCAL_BIN" CONFIGURE=false bash) ;;
  junie)
    binary=junie version=3959.5
    curl -fsSL https://junie.jetbrains.com/install.sh | JUNIE_VERSION="$version" bash ;;
  mistral-vibe)
    binary=vibe-acp version=3.1.0
    uv tool install "mistral-vibe==$version" ;;
  kiro)
    binary=kiro-cli version=3.0.0
    # --force: the script refuses to run without a terminal otherwise.
    curl -fsSL https://cli.kiro.dev/install | bash -s -- --force --no-modify-path --version "$version" ;;
  deepseek-harness)
    # As the plugin installs it (DSH_INSTALL_VERSION, DSH_ALLOW_SCRIPTS).
    binary=dsh version=0.2.1-rc.5
    npm install -g \
      --allow-scripts=@deepseek-ai/dsh-subprocess-local,koffi,node-pty,@google/genai,protobufjs \
      "@deepseek-ai/dsh@$version" ;;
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
