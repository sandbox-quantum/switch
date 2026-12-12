# Claude Code on OpenRouter's Anthropic-compatible API (ANTHROPIC_BASE_URL at /api):
# reachable at the route level, but not proposed for Cloud (Claude Code gets Bedrock only).
# stub-models: anthropic/claude-sonnet-5
export ANTHROPIC_BASE_URL="$STUB/api"
export ANTHROPIC_AUTH_TOKEN=stubkey-openrouter
export ANTHROPIC_API_KEY=''
prompt() { claude -p "$PROMPT" --model "${MODEL:-anthropic/claude-sonnet-5}" --output-format text; }
