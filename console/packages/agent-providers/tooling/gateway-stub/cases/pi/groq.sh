# Pi on a Groq key: the gateway as the `groq` provider's baseUrl (default
# https://api.groq.com/openai/v1). Pi's groq provider speaks chat completions.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export PI_PROVIDER=groq MODEL="${MODEL:-openai/gpt-oss-120b}"
export SWITCH_PI_GROQ_BASE_URL="$STUB/openai/v1" GROQ_API_KEY=stubkey-groq
prompt() { pi_prompt; }
models() { pi_models; }
