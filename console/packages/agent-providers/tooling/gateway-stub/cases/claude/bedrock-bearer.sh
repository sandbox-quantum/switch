# Claude Code on a Bedrock API key as it runs on a person's own computer
# (AWS_BEARER_TOKEN_BEDROCK), pointed at the stub: which header carries the key.
# stub-models: eu.anthropic.claude-sonnet-5
export CLAUDE_CODE_USE_BEDROCK=1
export AWS_REGION=eu-central-1
export AWS_BEARER_TOKEN_BEDROCK=stubkey-bedrock
export ANTHROPIC_BEDROCK_BASE_URL="$STUB"
export AWS_EC2_METADATA_DISABLED=true
export ANTHROPIC_API_KEY='' CLAUDE_CODE_OAUTH_TOKEN=''
prompt() { claude -p "$PROMPT" --model "${MODEL:-eu.anthropic.claude-sonnet-5}" --output-format text; }
