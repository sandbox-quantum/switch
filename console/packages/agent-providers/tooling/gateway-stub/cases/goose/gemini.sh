# Goose on a Gemini API key: its native `google` provider, host from GOOGLE_HOST.
export GOOSE_PROVIDER=google
export GOOSE_MODEL="${MODEL:-gemini-2.5-pro}"
export GOOGLE_HOST="$STUB"
export GOOGLE_API_KEY=stubkey-gemini
export GOOSE_DISABLE_KEYRING=1 GOOSE_DISABLE_SESSION_NAMING=true
prompt() { goose run --no-session -q -t "$PROMPT"; }
# Goose in ACP mode, as Switch runs it: session/new lists the provider's models.
models() { node /opt/gateway-stub/cases/goose/acp-models.mjs; }
