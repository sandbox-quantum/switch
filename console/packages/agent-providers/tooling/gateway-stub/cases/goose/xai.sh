# Goose on an xAI key: its native `xai` provider. XAI_HOST is the API base, with /v1.
export GOOSE_PROVIDER=xai
export GOOSE_MODEL="${MODEL:-grok-4}"
export XAI_HOST="$STUB/v1"
export XAI_API_KEY=stubkey-xai
export GOOSE_DISABLE_KEYRING=1 GOOSE_DISABLE_SESSION_NAMING=true
prompt() { goose run --no-session -q -t "$PROMPT"; }
# Goose in ACP mode, as Switch runs it: session/new lists the provider's models.
models() { node /opt/gateway-stub/cases/goose/acp-models.mjs; }
