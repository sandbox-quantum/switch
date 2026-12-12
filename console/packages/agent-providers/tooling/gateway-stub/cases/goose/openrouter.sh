# Goose on an OpenRouter key: its native `openrouter` provider, host from OPENROUTER_HOST.
export GOOSE_PROVIDER=openrouter
export GOOSE_MODEL="${MODEL:-anthropic/claude-sonnet-5}"
export OPENROUTER_HOST="$STUB"
export OPENROUTER_API_KEY=stubkey-openrouter
export GOOSE_DISABLE_KEYRING=1 GOOSE_DISABLE_SESSION_NAMING=true
prompt() { goose run --no-session -q -t "$PROMPT"; }
# Goose in ACP mode, as Switch runs it: session/new lists the provider's models.
models() { node /opt/gateway-stub/cases/goose/acp-models.mjs; }
