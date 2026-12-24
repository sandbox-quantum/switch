# Qwen Code on a groq key: as OpenAI (Chat Completions), with the base URL at the gateway's groq path.
source "$(dirname "${BASH_SOURCE[0]}")/common.bash"
export OPENAI_API_KEY=stubkey-groq OPENAI_BASE_URL="$STUB/openai/v1" OPENAI_MODEL="${MODEL:-llama-3.3-70b-versatile}"
prompt() { qwen_prompt; }
models() { qwen_acp_models; }
