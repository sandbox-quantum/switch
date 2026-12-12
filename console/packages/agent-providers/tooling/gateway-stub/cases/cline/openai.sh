# Cline on an OpenAI key, over ACP: provider `openai-native`, the gateway as `baseUrl` (OpenAI SDK style, with /v1).
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export CLINE_PROVIDER=openai-native
export CLINE_API_KEY=stubkey-openai
export CLINE_MODEL="${MODEL:-gpt-5}"
cline_settings openai-native "{\"model\":\"$CLINE_MODEL\",\"baseUrl\":\"$STUB/v1\"}"
prompt() { cline_acp_prompt; }
