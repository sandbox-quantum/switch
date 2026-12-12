# Cline on an Anthropic key, over ACP: provider `anthropic`, the gateway as `baseUrl` in its settings file.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export CLINE_PROVIDER=anthropic
export CLINE_API_KEY=stubkey-anthropic
export CLINE_MODEL="${MODEL:-claude-sonnet-5}"
cline_settings anthropic "{\"model\":\"$CLINE_MODEL\",\"baseUrl\":\"$STUB/v1\"}"
prompt() { cline_acp_prompt; }
