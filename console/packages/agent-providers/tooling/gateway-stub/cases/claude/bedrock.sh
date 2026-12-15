# Claude Code on a Bedrock API key behind the gateway (design Decision 4): its Bedrock
# mode with AWS auth skipped, so it sends no credential at all, and the gateway's token
# in the base URL's path (`/t/<token>`), as its Vertex plan does.
# stub-models: eu.anthropic.claude-sonnet-5
export CLAUDE_CODE_USE_BEDROCK=1
export CLAUDE_CODE_SKIP_BEDROCK_AUTH=1
export AWS_REGION=eu-central-1
export ANTHROPIC_BEDROCK_BASE_URL="$STUB/t/stubkey-gateway-token"
export ANTHROPIC_API_KEY='' CLAUDE_CODE_OAUTH_TOKEN=''
prompt() { claude -p "$PROMPT" --model "${MODEL:-eu.anthropic.claude-sonnet-5}" --output-format text; }
