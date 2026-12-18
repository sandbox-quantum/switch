# Qwen Code on an OpenAI key: environment alone (key, base URL and model all set). Chat Completions.
source "$(dirname "${BASH_SOURCE[0]}")/common.bash"
export OPENAI_API_KEY=stubkey-openai OPENAI_BASE_URL="$STUB/v1" OPENAI_MODEL="${MODEL:-gpt-5}"
prompt() { qwen_prompt; }
models() { qwen_acp_models; }
