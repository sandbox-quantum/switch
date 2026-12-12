# Pi on an Anthropic key: the extension registers the gateway as the
# `anthropic` provider's baseUrl (as Switch does today); the key is the token.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export PI_PROVIDER=anthropic MODEL="${MODEL:-claude-sonnet-4-5}"
export SWITCH_PI_ANTHROPIC_BASE_URL="$STUB" ANTHROPIC_API_KEY=stubkey-anthropic
prompt() { pi_prompt; }
models() { pi_models; }
