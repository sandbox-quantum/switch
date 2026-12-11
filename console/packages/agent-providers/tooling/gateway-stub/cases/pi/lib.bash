# Shared by the Pi cases. Pi reads no base URL from its environment, so a
# Switch session's extension (`-e`, PI_EXTENSION_SOURCE in src/pi/extension.ts)
# registers the gateway as the built-in provider's baseUrl, keeping its models
# and its own auth. This is that extension's registerProvider part, widened to
# every model provider: SWITCH_PI_<PROVIDER>_BASE_URL.
cat >"$HOME/switch-ext.mjs" <<'JS'
const BASE_URL_ENV = {
  anthropic: 'SWITCH_PI_ANTHROPIC_BASE_URL',
  openai: 'SWITCH_PI_OPENAI_BASE_URL',
  google: 'SWITCH_PI_GOOGLE_BASE_URL',
  'google-vertex': 'SWITCH_PI_GOOGLE_VERTEX_BASE_URL',
  'amazon-bedrock': 'SWITCH_PI_AMAZON_BEDROCK_BASE_URL',
  xai: 'SWITCH_PI_XAI_BASE_URL',
  openrouter: 'SWITCH_PI_OPENROUTER_BASE_URL',
  groq: 'SWITCH_PI_GROQ_BASE_URL',
};
export default function switchStub(pi) {
  for (const [provider, name] of Object.entries(BASE_URL_ENV)) {
    const baseUrl = process.env[name];
    if (baseUrl) pi.registerProvider(provider, { baseUrl });
  }
}
JS
export PI_EXT="$HOME/switch-ext.mjs"
# One headless turn, as a session's turn (Switch runs `--mode rpc`; the calls
# to the model are the same), with no other extension, skill or context file.
pi_prompt() { pi -p --no-session -ne -ns -nc -np --no-themes -na -e "$PI_EXT" --provider "$PI_PROVIDER" --model "$MODEL" "$PROMPT"; }
pi_models() { pi -ne -na -e "$PI_EXT" --list-models "$PI_PROVIDER/"; }
export -f pi_prompt pi_models
