# Cline on an xAI key, over ACP: provider `xai`, the gateway as `baseUrl` (with /v1).
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export CLINE_PROVIDER=xai
export CLINE_API_KEY=stubkey-xai
export CLINE_MODEL="${MODEL:-grok-4}"
cline_settings xai "{\"model\":\"$CLINE_MODEL\",\"baseUrl\":\"$STUB/v1\"}"
prompt() { cline_acp_prompt; }
