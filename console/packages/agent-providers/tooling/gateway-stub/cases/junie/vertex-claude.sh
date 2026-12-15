# Junie on Claude in Vertex AI: a custom model profile of apiType Anthropic whose baseUrl is the full
# publishers/anthropic rawPredict URL, gateway token in the path, and the Vertex anthropic_version added
# to the body with extraBody. Junie still sends `model` in the body and calls one URL for every request
# (rawPredict only, never streamRawPredict), which Vertex's Claude endpoint may not accept: checked
# against the stub only.
# stub-models: claude-sonnet-5,claude-haiku-4-5
export JUNIE_HOME="$HOME/.junie"
export VERTEX_PROJECT=stub-project VERTEX_REGION=europe-west1
models_url="$STUB/t/stubkey-vertex/v1/projects/$VERTEX_PROJECT/locations/$VERTEX_REGION/publishers/anthropic/models"
mkdir -p "$JUNIE_HOME/models"
cat >"$JUNIE_HOME/models/switch.json" <<JSON
{ "id": "${MODEL:-claude-sonnet-5}", "displayName": "Switch gateway", "apiType": "Anthropic",
  "baseUrl": "$models_url/${MODEL:-claude-sonnet-5}:rawPredict", "maxContextLength": 200000,
  "extraBody": { "anthropic_version": "vertex-2023-10-16" },
  "fasterModel": { "id": "${FAST_MODEL:-claude-haiku-4-5}",
    "baseUrl": "$models_url/${FAST_MODEL:-claude-haiku-4-5}:rawPredict" } }
JSON
prompt() { junie --skip-update-check --model custom:switch --output-format text "$PROMPT"; }
models() { junie --skip-update-check list-models; }
