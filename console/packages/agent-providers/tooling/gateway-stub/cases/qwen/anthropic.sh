# Qwen Code on an Anthropic key: environment alone (Qwen picks the anthropic auth type when the key,
# base URL and model are all set). For a base URL not on anthropic.com it sends the key as
# Authorization: Bearer (the SDK's authToken), not x-api-key.
source "$(dirname "${BASH_SOURCE[0]}")/common.bash"
export ANTHROPIC_API_KEY=stubkey-anthropic ANTHROPIC_BASE_URL="$STUB" ANTHROPIC_MODEL="${MODEL:-claude-sonnet-5}"
prompt() { qwen_prompt; }
models() { qwen_acp_models; }
