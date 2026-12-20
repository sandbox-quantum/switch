# Junie on an OpenRouter key: a custom model profile of apiType OpenAICompletion at the gateway's
# /api/v1/chat/completions. (Junie's OpenRouter proxy kind is reserved, not functional.)
# The key variable must be one Junie's host passes (adapter inheritEnv) and must NOT be a
# JUNIE_<PROVIDER>_API_KEY: with one of those set, ACP sessions use Junie's built-in provider (fixed
# host, no base URL) instead of the profile. JUNIE_LITELLM_API_KEY (with JUNIE_LITELLM_URL unset) works.
# Model listing: `junie list-models` reads the profiles and its own catalogue, and calls nothing.
# stub-models: anthropic/claude-sonnet-5,anthropic/claude-haiku-4-5
export JUNIE_HOME="$HOME/.junie"
export JUNIE_LITELLM_API_KEY=stubkey-openrouter
mkdir -p "$JUNIE_HOME/models"
cat >"$JUNIE_HOME/models/switch.json" <<JSON
{ "id": "${MODEL:-anthropic/claude-sonnet-5}", "displayName": "Switch gateway", "apiType": "OpenAICompletion",
  "baseUrl": "$STUB/api/v1/chat/completions", "apiKey": "\${JUNIE_LITELLM_API_KEY}", "maxContextLength": 128000,
  "fasterModel": { "id": "${FAST_MODEL:-anthropic/claude-haiku-4-5}" } }
JSON
prompt() { junie --skip-update-check --model custom:switch --output-format text "$PROMPT"; }
models() { junie --skip-update-check list-models; }
