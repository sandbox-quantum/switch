# Junie on an Anthropic key: a custom model profile ($JUNIE_HOME/models/<id>.json) of apiType
# Anthropic whose baseUrl is the gateway's full Messages URL, and the profile chosen with
# `custom:<id>` (--model, or "model" in $JUNIE_HOME/config.json for ACP). Junie's built-in Anthropic
# provider (JUNIE_ANTHROPIC_API_KEY + JUNIE_LLM_PROVIDER) takes no base URL.
# The key variable must be one Junie's host passes (adapter inheritEnv) and must NOT be a
# JUNIE_<PROVIDER>_API_KEY: with one of those set, ACP sessions use Junie's built-in provider (fixed
# host, no base URL) instead of the profile. JUNIE_LITELLM_API_KEY (with JUNIE_LITELLM_URL unset) works.
# Model listing: `junie list-models` reads the profiles and its own catalogue, and calls nothing.
# stub-models: claude-sonnet-5,claude-haiku-4-5
export JUNIE_HOME="$HOME/.junie"
export JUNIE_LITELLM_API_KEY=stubkey-anthropic
mkdir -p "$JUNIE_HOME/models"
cat >"$JUNIE_HOME/models/switch.json" <<JSON
{ "id": "${MODEL:-claude-sonnet-5}", "displayName": "Switch gateway", "apiType": "Anthropic",
  "baseUrl": "$STUB/v1/messages", "apiKey": "\${JUNIE_LITELLM_API_KEY}", "maxContextLength": 200000,
  "fasterModel": { "id": "${FAST_MODEL:-claude-haiku-4-5}" } }
JSON
prompt() { junie --skip-update-check --model custom:switch --output-format text "$PROMPT"; }
models() { junie --skip-update-check list-models; }
