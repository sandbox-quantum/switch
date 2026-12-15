# Pi on a Gemini API key: the gateway as the `google` provider's baseUrl, with
# the API version in it as Pi's own default has (generativelanguage…/v1beta).
source "$(dirname "${BASH_SOURCE[0]}")/lib.bash"
export PI_PROVIDER=google MODEL="${MODEL:-gemini-2.5-pro}"
export SWITCH_PI_GOOGLE_BASE_URL="$STUB/v1beta" GEMINI_API_KEY=stubkey-gemini
prompt() { pi_prompt; }
models() { pi_models; }
