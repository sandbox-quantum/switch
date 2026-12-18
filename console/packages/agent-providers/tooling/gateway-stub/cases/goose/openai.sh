# Goose on an OpenAI key: its native `openai` provider, host from OPENAI_HOST and the
# chat completions path from OPENAI_BASE_PATH (as Switch's loginEnvironment sets them).
export GOOSE_PROVIDER=openai
export GOOSE_MODEL="${MODEL:-gpt-5}"
export OPENAI_HOST="$STUB"
export OPENAI_BASE_PATH=v1/chat/completions
export OPENAI_API_KEY=stubkey-openai
export GOOSE_DISABLE_KEYRING=1 GOOSE_DISABLE_SESSION_NAMING=true
prompt() { goose run --no-session -q -t "$PROMPT"; }
# Goose in ACP mode, as Switch runs it: session/new lists the provider's models.
models() { node /opt/gateway-stub/cases/goose/acp-models.mjs; }
