# Shared by the Cline cases (sourced; not a case itself).
#
# Switch runs Cline over ACP (`cline --acp`, its sessions in-process with
# CLINE_SESSION_BACKEND_MODE=local), signed in with CLINE_API_KEY, which
# CLINE_PROVIDER names the provider of (the ACP mode refuses `session/new`
# without it). An endpoint comes only from the saved provider settings file,
# CLINE_PROVIDER_SETTINGS_PATH, whose shape is Cline's own:
#
#   {"version":1,"lastUsedProvider":"<id>","modes":{},
#    "providers":{"<id>":{"settings":{"provider":"<id>","model":"…","baseUrl":"…", …},
#                         "updatedAt":"…","tokenSource":"manual"}}}
#
# `cline auth -b` takes a base URL for OpenAI-compatible providers only, but the
# runtime reads `baseUrl` from the file for every provider.
#
# The key never goes in the file: CLINE_API_KEY is sent to the provider as its
# key (x-api-key, Bearer or x-goog-api-key, as the provider takes it). Cline
# lists models from its bundled catalog (`session/new` makes no request), so
# these cases have no `models` phase. It starts only on a model its catalog
# lists for the provider and otherwise on the provider's default without a
# word; a model then selected with `session/set_config_option` it runs as
# given, which is what Switch does (`launchModel`) and what cline_acp_prompt
# does here. Each run also tries data.cline.bot (its own
# telemetry; CLINE_TELEMETRY_DISABLED=1 does not stop it), which the box's
# egress refuses; the turn goes on.

export CLINE_PROVIDER_SETTINGS_PATH="$HOME/cline-settings/providers.json"
export CLINE_SESSION_BACKEND_MODE=local
export CLINE_MCP_SETTINGS_PATH="$HOME/cline-settings/cline_mcp_settings.json"
export CLINE_SESSION_DATA_DIR="$HOME/cline-sessions"

# cline_settings <provider id> <settings JSON object without "provider">
cline_settings() {
  mkdir -p "$(dirname "$CLINE_PROVIDER_SETTINGS_PATH")"
  printf '{"mcpServers":{}}\n' >"$CLINE_MCP_SETTINGS_PATH"
  node -e '
    const [id, extra, path] = process.argv.slice(1);
    const settings = { provider: id, ...JSON.parse(extra) };
    const file = { version: 1, lastUsedProvider: id, modes: {},
      providers: { [id]: { settings, updatedAt: new Date().toISOString(), tokenSource: "manual" } } };
    require("fs").writeFileSync(path, JSON.stringify(file, null, 2));
  ' "$1" "$2" "$CLINE_PROVIDER_SETTINGS_PATH"
}

# One turn over ACP, as a Switch session runs it: initialize, session/new,
# the login's model selected when the session started on another, then
# session/prompt. Prints the reply, the model the session is on, and the
# stop reason or error.
cline_acp_prompt() {
  node - "$PROMPT" <<'NODE'
const { spawn } = require('child_process');
const prompt = process.argv[2];
const child = spawn('cline', ['--acp'], { stdio: ['pipe', 'pipe', 'inherit'], cwd: process.env.HOME });
let buffer = '', id = 0, reply = '';
const pending = new Map();
const send = (method, params) => new Promise((resolve, reject) => {
  const n = ++id; pending.set(n, { resolve, reject });
  child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: n, method, params }) + '\n');
});
child.stdout.on('data', (chunk) => {
  buffer += chunk;
  let i;
  while ((i = buffer.indexOf('\n')) >= 0) {
    const line = buffer.slice(0, i); buffer = buffer.slice(i + 1);
    if (!line.trim()) continue;
    let msg; try { msg = JSON.parse(line); } catch { continue; }
    if (msg.id !== undefined && pending.has(msg.id) && !msg.method) {
      const p = pending.get(msg.id); pending.delete(msg.id);
      msg.error ? p.reject(msg.error) : p.resolve(msg.result);
    } else if (msg.method === 'session/update') {
      const u = msg.params?.update;
      if (u?.sessionUpdate === 'agent_message_chunk' && u.content?.type === 'text') reply += u.content.text;
    } else if (msg.method && msg.id !== undefined) {
      // A permission request or other ask: refuse it.
      child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { outcome: { outcome: 'cancelled' } } }) + '\n');
    }
  }
});
(async () => {
  try {
    await send('initialize', { protocolVersion: 1, clientCapabilities: { fs: { readTextFile: false, writeTextFile: false }, terminal: false } });
    const session = await send('session/new', { cwd: process.env.HOME, mcpServers: [] });
    console.log(`acp session model: ${session?.models?.currentModelId} (${session?.models?.availableModels?.length ?? 0} listed)`);
    const model = process.env.CLINE_MODEL?.trim();
    if (model && session?.models?.currentModelId !== model) {
      const selected = await send('session/set_config_option', { sessionId: session.sessionId, configId: 'model', value: model });
      console.log(`acp selected model: ${selected?.configOptions?.find((o) => o.id === 'model')?.currentValue}`);
    }
    const result = await send('session/prompt', { sessionId: session.sessionId, prompt: [{ type: 'text', text: prompt }] });
    console.log(`acp reply: ${reply.trim()}`);
    console.log(`acp stopReason: ${result?.stopReason}`);
    child.kill(); process.exit(result?.stopReason === 'end_turn' ? 0 : 1);
  } catch (error) {
    console.log(`acp reply: ${reply.trim()}`);
    console.log(`acp error: ${JSON.stringify(error).slice(0, 400)}`);
    child.kill(); process.exit(1);
  }
})();
NODE
}
export -f cline_acp_prompt

# Google credentials Cline's Vertex client can be pointed at the gateway with,
# at $HOME/google-credentials.json. With a project, Cline (google-auth-library)
# always gets an access token itself before a call, and ignores a service
# account's own `token_uri` (it posts to oauth2.googleapis.com). An
# `external_account` (workload identity federation) credential's `token_url`
# is honoured, though: Cline posts an STS exchange there and sends the
# `access_token` it gets back as `Authorization: Bearer`. The subject token is
# a placeholder; nothing in this file is a secret.
fake_external_account() {
  printf 'placeholder-subject-token\n' >"$HOME/google-subject-token"
  cat >"$HOME/google-credentials.json" <<JSON
{"type":"external_account",
 "audience":"//iam.googleapis.com/projects/0/locations/global/workloadIdentityPools/stub/providers/stub",
 "subject_token_type":"urn:ietf:params:oauth:token-type:jwt",
 "token_url":"$STUB/token",
 "credential_source":{"file":"$HOME/google-subject-token"}}
JSON
  export GOOGLE_APPLICATION_CREDENTIALS="$HOME/google-credentials.json"
}
