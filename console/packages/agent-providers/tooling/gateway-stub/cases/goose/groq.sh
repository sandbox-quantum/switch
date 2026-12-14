# Goose on a Groq key. Goose's bundled `groq` provider is declarative with a fixed
# base_url (api.groq.com) and no host setting, so the gateway is reached through a
# custom provider file of the same engine, whose base_url reads the host from the
# environment (the way Goose's own lemonade provider does). The file holds no key.
export GOOSE_PROVIDER=custom_groq
export GOOSE_MODEL="${MODEL:-llama-3.3-70b-versatile}"
export GROQ_HOST="$STUB"
export GROQ_API_KEY=stubkey-groq
mkdir -p "$HOME/.config/goose/custom_providers"
cat >"$HOME/.config/goose/custom_providers/custom_groq.json" <<'JSON'
{
  "name": "custom_groq",
  "engine": "openai",
  "display_name": "Groq (Switch gateway)",
  "description": "Groq through the provider gateway",
  "api_key_env": "GROQ_API_KEY",
  "base_url": "${GROQ_HOST}/openai/v1/chat/completions",
  "env_vars": [{ "name": "GROQ_HOST", "required": true, "secret": false, "primary": true }],
  "dynamic_models": true,
  "models": [],
  "supports_streaming": true
}
JSON
export GOOSE_DISABLE_KEYRING=1 GOOSE_DISABLE_SESSION_NAMING=true
prompt() { goose run --no-session -q -t "$PROMPT"; }
# Goose in ACP mode, as Switch runs it: session/new lists the provider's models.
models() { node /opt/gateway-stub/cases/goose/acp-models.mjs; }
