# Cline on an OpenRouter key, over ACP: provider `openrouter`, the gateway as `baseUrl` (with /api/v1).
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export CLINE_PROVIDER=openrouter
export CLINE_API_KEY=stubkey-openrouter
export CLINE_MODEL="${MODEL:-anthropic/claude-sonnet-5}"
cline_settings openrouter "{\"model\":\"$CLINE_MODEL\",\"baseUrl\":\"$STUB/api/v1\"}"
prompt() { cline_acp_prompt; }
