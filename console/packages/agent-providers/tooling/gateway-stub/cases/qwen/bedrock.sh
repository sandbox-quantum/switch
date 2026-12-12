# Qwen Code on Amazon Bedrock: no native Bedrock (no Converse/InvokeModel client in 0.29.7). It works
# only through Bedrock's Mantle endpoint (bedrock-mantle.<region>.api.aws), which serves Claude over the
# Anthropic Messages API at /anthropic/v1/messages: Qwen's anthropic auth type from the environment,
# with the base URL at the gateway's /anthropic path. Mantle's model ids have no inference-profile prefix
# (anthropic.claude-sonnet-5, not eu.…), and Mantle lists Claude in eu-west-1 but not eu-central-1.
source "$(dirname "${BASH_SOURCE[0]}")/common.bash"
export ANTHROPIC_API_KEY=stubkey-bedrock ANTHROPIC_BASE_URL="$STUB/anthropic" \
  ANTHROPIC_MODEL="${MODEL:-anthropic.claude-sonnet-5}"
prompt() { qwen_prompt; }
models() { qwen_acp_models; }
