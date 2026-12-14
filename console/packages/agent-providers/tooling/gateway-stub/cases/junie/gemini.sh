# Junie on a Gemini API key: a custom model profile of apiType Google. Junie POSTs a generateContent
# body to baseUrl exactly as given (it appends nothing), so baseUrl is the full model URL, one per role;
# it sends apiKey as Authorization: Bearer, which the Gemini API itself does not take (the gateway adds
# x-goog-api-key).
# The key variable must be one Junie's host passes (adapter inheritEnv) and must NOT be a
# JUNIE_<PROVIDER>_API_KEY: with one of those set, ACP sessions use Junie's built-in provider (fixed
# host, no base URL) instead of the profile. JUNIE_LITELLM_API_KEY (with JUNIE_LITELLM_URL unset) works.
# Model listing: `junie list-models` reads the profiles and its own catalogue, and calls nothing.
# stub-models: gemini-2.5-pro,gemini-2.5-flash
export JUNIE_HOME="$HOME/.junie"
export JUNIE_LITELLM_API_KEY=stubkey-gemini
mkdir -p "$JUNIE_HOME/models"
cat >"$JUNIE_HOME/models/switch.json" <<JSON
{ "id": "${MODEL:-gemini-2.5-pro}", "displayName": "Switch gateway", "apiType": "Google",
  "baseUrl": "$STUB/v1beta/models/${MODEL:-gemini-2.5-pro}:generateContent", "apiKey": "\${JUNIE_LITELLM_API_KEY}", "maxContextLength": 128000,
  "fasterModel": { "id": "${FAST_MODEL:-gemini-2.5-flash}",
    "baseUrl": "$STUB/v1beta/models/${FAST_MODEL:-gemini-2.5-flash}:generateContent" } }
JSON
prompt() { junie --skip-update-check --model custom:switch --output-format text "$PROMPT"; }
models() { junie --skip-update-check list-models; }
