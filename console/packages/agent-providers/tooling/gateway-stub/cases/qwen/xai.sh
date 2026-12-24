# Qwen Code on a xai key: as OpenAI (Chat Completions), with the base URL at the gateway's xai path.
source "$(dirname "${BASH_SOURCE[0]}")/common.bash"
export OPENAI_API_KEY=stubkey-xai OPENAI_BASE_URL="$STUB/v1" OPENAI_MODEL="${MODEL:-grok-4}"
prompt() { qwen_prompt; }
models() { qwen_acp_models; }
