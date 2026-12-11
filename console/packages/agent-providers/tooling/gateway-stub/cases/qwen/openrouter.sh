# Qwen Code on a openrouter key: as OpenAI (Chat Completions), with the base URL at the gateway's openrouter path.
source "$(dirname "${BASH_SOURCE[0]}")/common.bash"
export OPENAI_API_KEY=stubkey-openrouter OPENAI_BASE_URL="$STUB/api/v1" OPENAI_MODEL="${MODEL:-anthropic/claude-sonnet-5}"
prompt() { qwen_prompt; }
models() { qwen_acp_models; }
