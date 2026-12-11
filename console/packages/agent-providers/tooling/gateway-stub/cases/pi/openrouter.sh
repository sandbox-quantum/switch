# Pi on an OpenRouter key: the gateway as the `openrouter` provider's baseUrl
# (default https://openrouter.ai/api/v1). Pi's OpenRouter catalog sends most
# models over chat completions, and Anthropic's (anthropic/…) over the Messages
# API at https://openrouter.ai/api; the prompt phase runs one of each.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export PI_PROVIDER=openrouter MODEL="${MODEL:-openai/gpt-5}"
export SWITCH_PI_OPENROUTER_BASE_URL="$STUB/api/v1" OPENROUTER_API_KEY=stubkey-openrouter
prompt() { pi_prompt; echo "--- anthropic/claude-sonnet-5"; MODEL=anthropic/claude-sonnet-5 pi_prompt; }
models() { pi_models; }
