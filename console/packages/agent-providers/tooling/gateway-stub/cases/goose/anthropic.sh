# Goose on an Anthropic key: its native `anthropic` provider, host from ANTHROPIC_HOST.
export GOOSE_PROVIDER=anthropic
export GOOSE_MODEL="${MODEL:-claude-sonnet-5}"
export ANTHROPIC_HOST="$STUB"
export ANTHROPIC_API_KEY=stubkey-anthropic
export GOOSE_DISABLE_KEYRING=1 GOOSE_DISABLE_SESSION_NAMING=true
prompt() { goose run --no-session -q -t "$PROMPT"; }
# Goose in ACP mode, as Switch runs it: session/new lists the provider's models.
models() { node /opt/gateway-stub/cases/goose/acp-models.mjs; }
