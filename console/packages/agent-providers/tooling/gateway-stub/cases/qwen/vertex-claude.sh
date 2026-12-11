# Qwen Code on Claude in Vertex AI: not possible. Qwen has no Anthropic-on-Vertex client (no
# rawPredict/streamRawPredict anywhere in 0.29.7). Its anthropic protocol posts <baseUrl>/v1/messages
# with the model in the body, which Vertex does not serve, and its vertex-ai protocol is Gemini's
# generateContent. This case shows what the anthropic protocol calls when pointed at Vertex's path.
source "$(dirname "${BASH_SOURCE[0]}")/common.bash"
export ANTHROPIC_API_KEY=stubkey-vertex ANTHROPIC_MODEL="${MODEL:-claude-sonnet-5}" \
  ANTHROPIC_BASE_URL="$STUB/v1/projects/stub-project/locations/europe-west1/publishers/anthropic"
prompt() { qwen_prompt; }
