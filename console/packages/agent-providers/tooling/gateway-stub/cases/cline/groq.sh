# Cline on a Groq key, over ACP: provider `groq`, the gateway as `baseUrl` (with /openai/v1).
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export CLINE_PROVIDER=groq
export CLINE_API_KEY=stubkey-groq
export CLINE_MODEL="${MODEL:-llama-3.3-70b-versatile}"
cline_settings groq "{\"model\":\"$CLINE_MODEL\",\"baseUrl\":\"$STUB/openai/v1\"}"
prompt() { cline_acp_prompt; }
