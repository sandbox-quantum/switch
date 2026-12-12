# Pi on an xAI key: the gateway as the `xai` provider's baseUrl (default
# https://api.x.ai/v1). Pi's xai provider speaks the Responses API.
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export PI_PROVIDER=xai MODEL="${MODEL:-grok-4.5}"
export SWITCH_PI_XAI_BASE_URL="$STUB/v1" XAI_API_KEY=stubkey-xai
prompt() { pi_prompt; }
models() { pi_models; }
