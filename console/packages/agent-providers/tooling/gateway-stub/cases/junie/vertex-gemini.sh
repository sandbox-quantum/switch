# Junie on Gemini in Vertex AI: a custom model profile of apiType Google whose baseUrl is the full
# publishers/google generateContent URL for the login's project and region, with the gateway token in
# the path (/t/<token>, as Claude Code's Vertex route has it) and no apiKey, so Junie sends no
# Authorization header and never needs Google credentials of its own. A Vertex key in apiKey would go as
# Authorization: Bearer, which Vertex takes for an OAuth access token.
# stub-models: gemini-2.5-pro,gemini-2.5-flash
export JUNIE_HOME="$HOME/.junie"
export VERTEX_PROJECT=stub-project VERTEX_REGION=europe-west1
models_url="$STUB/t/stubkey-vertex/v1/projects/$VERTEX_PROJECT/locations/$VERTEX_REGION/publishers/google/models"
mkdir -p "$JUNIE_HOME/models"
cat >"$JUNIE_HOME/models/switch.json" <<JSON
{ "id": "${MODEL:-gemini-2.5-pro}", "displayName": "Switch gateway", "apiType": "Google",
  "baseUrl": "$models_url/${MODEL:-gemini-2.5-pro}:generateContent", "maxContextLength": 128000,
  "fasterModel": { "id": "${FAST_MODEL:-gemini-2.5-flash}",
    "baseUrl": "$models_url/${FAST_MODEL:-gemini-2.5-flash}:generateContent" } }
JSON
prompt() { junie --skip-update-check --model custom:switch --output-format text "$PROMPT"; }
models() { junie --skip-update-check list-models; }
