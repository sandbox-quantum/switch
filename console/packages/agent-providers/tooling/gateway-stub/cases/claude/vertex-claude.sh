# Claude Code on Vertex behind the gateway, as gatewayPlanFor's Vertex plan sets it: Google
# auth skipped, the gateway's token in the base URL's path.
# stub-models: claude-sonnet-5
export CLAUDE_CODE_USE_VERTEX=1
export CLAUDE_CODE_SKIP_VERTEX_AUTH=1
export ANTHROPIC_VERTEX_PROJECT_ID=stub-project
export CLOUD_ML_REGION=europe-west1
export ANTHROPIC_VERTEX_BASE_URL="$STUB/t/stubkey-gateway-token/v1"
export ANTHROPIC_API_KEY='' CLAUDE_CODE_OAUTH_TOKEN=''
prompt() { claude -p "$PROMPT" --model "${MODEL:-claude-sonnet-5}" --output-format text; }
