# Junie on an Amazon Bedrock API key, native runtime: a `Bedrock` proxy in $JUNIE_HOME/config.json
# whose api-url is the gateway, selected as the provider. Junie POSTs Anthropic-on-Bedrock bodies to
# <api-url>/model/<id>/invoke (never converse or a stream route), the region-prefixed inference-profile
# ids in available-models passing through as they are; the first is the primary model, the second the
# faster one. The proxy's headers are sent as written: ${VAR} is NOT expanded there (checked), so the
# token is written into the file. No Mantle needed. Model listing: `junie list-models` calls nothing.
# stub-models: eu.anthropic.claude-sonnet-5,eu.anthropic.claude-haiku-4-5-20251001-v1:0
export JUNIE_HOME="$HOME/.junie"
export GATEWAY_TOKEN=stubkey-bedrock
mkdir -p "$JUNIE_HOME"
cat >"$JUNIE_HOME/config.json" <<JSON
{ "proxies": [ { "name": "switch-bedrock", "kind": "Bedrock", "api-url": "$STUB",
    "available-models": ["${MODEL:-eu.anthropic.claude-sonnet-5}", "${FAST_MODEL:-eu.anthropic.claude-haiku-4-5-20251001-v1:0}"],
    "headers": ["Authorization: Bearer $GATEWAY_TOKEN"] } ],
  "provider": "switch-bedrock" }
JSON
prompt() { junie --skip-update-check --output-format text "$PROMPT"; }
models() { junie --skip-update-check list-models; }
