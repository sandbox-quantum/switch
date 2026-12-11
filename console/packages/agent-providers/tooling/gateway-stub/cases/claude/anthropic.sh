# Claude Code on an Anthropic key: the gateway's address as ANTHROPIC_BASE_URL.
export ANTHROPIC_BASE_URL="$STUB"
export ANTHROPIC_API_KEY=stubkey-anthropic
prompt() { claude -p "$PROMPT" --model claude-sonnet-5 --output-format text; }
