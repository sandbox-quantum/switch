# Qwen Code on a Gemini API key: environment alone. Qwen picks its gemini auth type when GEMINI_API_KEY
# and GEMINI_MODEL are set; it reads no base URL of its own for it, but the Google Gen AI SDK it uses
# takes GOOGLE_GEMINI_BASE_URL. (A settings.json provider with "baseUrl" works the same way.) With a
# base URL that isn't Google's, Qwen sends the key both as x-goog-api-key and as Authorization: Bearer.
source "$(dirname "${BASH_SOURCE[0]}")/common.bash"
export GEMINI_API_KEY=stubkey-gemini GEMINI_MODEL="${MODEL:-gemini-2.5-pro}" GOOGLE_GEMINI_BASE_URL="$STUB"
prompt() { qwen_prompt; }
models() { qwen_acp_models; }
