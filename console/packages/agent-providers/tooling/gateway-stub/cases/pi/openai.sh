# Pi on an OpenAI key: the gateway as the `openai` provider's baseUrl (its SDK's
# form, with /v1), as Switch does today. Pi's openai provider speaks Responses.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export PI_PROVIDER=openai MODEL="${MODEL:-gpt-5}"
export SWITCH_PI_OPENAI_BASE_URL="$STUB/v1" OPENAI_API_KEY=stubkey-openai
prompt() { pi_prompt; }
models() { pi_models; }
