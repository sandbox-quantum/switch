# Junie on an OpenAI key: a custom model profile of apiType OpenAIResponses at the gateway's full
# Responses URL (OpenAICompletion at /v1/chat/completions works the same way).
# The key variable must be one Junie's host passes (adapter inheritEnv) and must NOT be a
# JUNIE_<PROVIDER>_API_KEY: with one of those set, ACP sessions use Junie's built-in provider (fixed
# host, no base URL) instead of the profile. JUNIE_LITELLM_API_KEY (with JUNIE_LITELLM_URL unset) works.
# Model listing: `junie list-models` reads the profiles and its own catalogue, and calls nothing.
# stub-models: gpt-5,gpt-5-mini
export JUNIE_HOME="$HOME/.junie"
export JUNIE_LITELLM_API_KEY=stubkey-openai
mkdir -p "$JUNIE_HOME/models"
cat >"$JUNIE_HOME/models/switch.json" <<JSON
{ "id": "${MODEL:-gpt-5}", "displayName": "Switch gateway", "apiType": "OpenAIResponses",
  "baseUrl": "$STUB/v1/responses", "apiKey": "\${JUNIE_LITELLM_API_KEY}", "maxContextLength": 128000,
  "fasterModel": { "id": "${FAST_MODEL:-gpt-5-mini}" } }
JSON
prompt() { junie --skip-update-check --model custom:switch --output-format text "$PROMPT"; }
models() { junie --skip-update-check list-models; }
