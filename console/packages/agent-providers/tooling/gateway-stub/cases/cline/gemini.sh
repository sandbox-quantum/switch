# Cline on a Gemini API key, over ACP: provider `gemini`, the gateway as `baseUrl` (with /v1beta).
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export CLINE_PROVIDER=gemini
export CLINE_API_KEY=stubkey-gemini
export CLINE_MODEL="${MODEL:-gemini-2.5-pro}"
cline_settings gemini "{\"model\":\"$CLINE_MODEL\",\"baseUrl\":\"$STUB/v1beta\"}"
prompt() { cline_acp_prompt; }
