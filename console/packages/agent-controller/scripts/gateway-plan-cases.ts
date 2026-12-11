/**
 * Checks the box's model provider login plans end to end with the real CLIs:
 * for each CLI and model provider the box fronts (`box.modelProviders`, and
 * Claude Code's Bedrock login), it takes the environment and files the
 * controller's plan gives an agent (`gatewayPlanFor`, with the agent hosts'
 * own file writing for Cline and Junie), runs the pinned CLI on them in the
 * gateway-stub image (`agent-providers/tooling/gateway-stub`), and checks the
 * recording stub saw the model provider's inference route, with the gateway
 * token where the CLI sends its key. Fake keys only: the stub answers.
 *
 *   pnpm exec tsx scripts/gateway-plan-cases.ts generate <dir>
 *   <docker> run --rm --network none -v <dir>:/plans:ro -v <out>:/out \
 *     switch-gateway-stub:dev $(cd <dir> && ls cases/*.sh | sed 's|^|/plans/|')
 *   pnpm exec tsx scripts/gateway-plan-cases.ts check <dir> <out>
 *
 * (`run-gateway-plan-cases.sh` beside this does all three.)
 */
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import {
  bedrockLoginCredential,
  modelKeyLoginCredential,
  PROVIDER_RUNTIMES,
  prepareJunieGatewayHome,
  writeClineGatewaySettings,
} from '@switch-console/agent-providers';
import { PI_EXTENSION_SOURCE } from '../../agent-providers/src/pi/extension';
import { ChatgptTokenCache } from '../src/box/chatgpt-tokens';
import { gatewayPlanFor, VertexTokenCache } from '../src/box/gateway-logins';
import type { GivenLogin } from '../src/sealed-logins';

/** Where the stub listens in the image, as the agents' gateway does on a box. */
const ENDPOINT = 'http://127.0.0.1:8080';
/** The agent's gateway token: the stub records where a value with `stubkey` in it went. */
const TOKEN = 'swpg_stubkey_gateway_token_000000000000000000';
/** The CLIs this runs, and how each runs one headless turn, as a Switch session does. */
const CLIS = ['claude', 'goose', 'pi', 'qwen', 'cline', 'junie'] as const;

/** A throwaway service account's shape: it signs nothing, and Pi and Junie never see it. */
const SERVICE_ACCOUNT = JSON.stringify({
  type: 'service_account',
  client_email: 'switch-test@example-project.iam.gserviceaccount.com',
  private_key: '-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n',
});

const MODELS: Record<string, string> = {
  anthropic: 'claude-sonnet-5',
  openai: 'gpt-5',
  google: 'gemini-2.5-pro',
  vertex: 'gemini-2.5-pro',
  xai: 'grok-4',
  openrouter: 'openai/gpt-5',
  groq: 'llama-3.3-70b-versatile',
  'amazon-bedrock': 'eu.anthropic.claude-sonnet-5',
};

/** The model provider's inference route, as each CLI calls it through the gateway. */
function expectedRoute(cli: string, provider: string): RegExp {
  switch (provider) {
    case 'anthropic':
      return /^POST \/v1\/messages$/;
    case 'openai':
      return /^POST \/v1\/(responses|chat\/completions)$/;
    case 'google':
      return /^POST \/v1beta\/models\/[^/]+:(streamGenerateContent|generateContent)$/;
    case 'vertex':
      return cli === 'pi'
        ? /^POST \/v1\/publishers\/google\/models\/[^/]+:streamGenerateContent$/
        : /^POST \/t\/\{token\}\/v1\/projects\/example-project\/locations\/europe-west1\/publishers\/google\/models\/[^/]+:generateContent$/;
    case 'xai':
      return /^POST \/v1\/(chat\/completions|responses)$/;
    case 'openrouter':
      return /^POST \/api\/v1\/(chat\/completions|messages)$/;
    case 'groq':
      return /^POST \/openai\/v1\/chat\/completions$/;
    case 'amazon-bedrock':
      if (cli === 'qwen') return /^POST \/anthropic\/v1\/messages$/;
      if (cli === 'claude')
        return /^POST \/t\/\{token\}\/model\/[^/]+\/invoke-with-response-stream$/;
      return /^POST \/model\/[^/]+\/(converse-stream|converse|invoke|invoke-with-response-stream)$/;
    default:
      throw new Error(`No route known for ${provider}.`);
  }
}

function caches() {
  return {
    vertex: new VertexTokenCache(),
    chatgpt: new ChatgptTokenCache(() => {
      throw new Error('no ChatGPT sign-in here');
    }),
  };
}

function loginFor(cli: string, provider: string): GivenLogin {
  if (cli === 'claude')
    return {
      status: 'connected',
      provider: 'claude',
      revision: '1',
      kind: 'bedrock',
      credential: bedrockLoginCredential({
        key: 'stubkey-REAL-KEY',
        region: 'eu-central-1',
        model: MODELS['amazon-bedrock'],
      }),
    } as GivenLogin;
  const region =
    provider === 'amazon-bedrock' ? (cli === 'qwen' ? 'eu-west-1' : 'eu-central-1') : undefined;
  return {
    status: 'connected',
    provider: cli,
    revision: '1',
    kind: 'model-key',
    credential:
      provider === 'vertex'
        ? modelKeyLoginCredential({
            provider,
            key: SERVICE_ACCOUNT,
            project: 'example-project',
            region: 'europe-west1',
            model: MODELS.vertex,
          })
        : modelKeyLoginCredential({
            provider,
            key: 'stubkey-REAL-KEY',
            model: MODELS[provider],
            ...(region ? { region } : {}),
          }),
  } as GivenLogin;
}

const quote = (value: string) => `'${value.replaceAll("'", `'\\''`)}'`;

/** One headless turn of `cli`, as a case file's `prompt` runs it. */
function promptOf(cli: string, env: Record<string, string>): string {
  switch (cli) {
    case 'claude':
      return 'claude -p "$PROMPT" --output-format text';
    case 'goose':
      return 'GOOSE_DISABLE_SESSION_NAMING=true goose run --no-session -q -t "$PROMPT"';
    case 'pi': {
      const [provider, ...model] = (env.SWITCH_PI_LOGIN_MODEL ?? '').split('/');
      return (
        `SWITCH_PI_SESSION="$HOME/pi-session.json" pi -p --no-session -ne -ns -nc -np --no-themes -na ` +
        `-e "$HOME/switch-ext.mjs" --provider ${quote(provider!)} --model ${quote(model.join('/'))} "$PROMPT"`
      );
    }
    case 'qwen':
      return 'qwen -p "$PROMPT" --approval-mode yolo --output-format text';
    case 'cline':
      return 'cline_acp_prompt';
    case 'junie':
      return 'junie --skip-update-check --output-format text "$PROMPT"';
    default:
      throw new Error(cli);
  }
}

async function generate(dir: string): Promise<void> {
  mkdirSync(join(dir, 'cases'), { recursive: true });
  const index: { name: string; cli: string; provider: string }[] = [];
  for (const cli of CLIS) {
    const providers =
      cli === 'claude'
        ? ['amazon-bedrock']
        : (PROVIDER_RUNTIMES.find((runtime) => runtime.id === cli)?.box?.modelProviders ?? []);
    for (const provider of providers) {
      const name = `${cli}-${provider}`;
      const plan = gatewayPlanFor(loginFor(cli, provider), caches());
      if (!plan) throw new Error(`The box fronts no ${provider} login for ${cli}.`);
      const home = join(dir, 'homes', name);
      mkdirSync(home, { recursive: true });
      let env = plan.env(ENDPOINT, TOKEN, '/agent-root');
      if (JSON.stringify(env).includes('REAL-KEY'))
        throw new Error(`${name}: the key reached the env.`);
      // What the agent host's launch writes, as Cline's and Junie's adapters do.
      const after: string[] = [];
      if (cli === 'cline') {
        await writeClineGatewaySettings(home, env);
        const { SWITCH_CLINE_PROVIDER_SETTINGS: _settings, ...rest } = env;
        env = rest;
        after.push('export CLINE_PROVIDER_SETTINGS_PATH="$HOME/providers.json"');
      }
      if (cli === 'junie') {
        const prepared = await prepareJunieGatewayHome({
          ...env,
          JUNIE_HOME: join(home, 'junie-home'),
        });
        const { JUNIE_HOME: _home, ...rest } = prepared.env;
        env = rest;
        after.push('export JUNIE_HOME="$HOME/junie-home"');
      }
      if (cli === 'pi') {
        writeFileSync(join(home, 'switch-ext.mjs'), PI_EXTENSION_SOURCE);
        after.push(`printf '%s' '{"mcpServers":{}}' > "$HOME/pi-session.json"`);
      }
      for (const file of ['providers.json', 'junie-home']) {
        const path = join(home, file);
        if (
          existsSync(path) &&
          readFileSync(
            join(home, file === 'junie-home' ? 'junie-home/config.json' : file),
            'utf8'
          ).includes('REAL-KEY')
        )
          throw new Error(`${name}: the key reached ${file}.`);
      }
      const lines = [
        `# ${cli} on ${provider}, with the environment and files the box's plan gives an agent.`,
        ...(cli === 'cline' ? ['source /opt/gateway-stub/cases/cline/lib.bash'] : []),
        `cp -R /plans/homes/${name}/. "$HOME/"`,
        ...Object.entries(env).map(([key, value]) => `export ${key}=${quote(value)}`),
        ...after,
        `prompt() { ${promptOf(cli, env)}; }`,
        '',
      ];
      writeFileSync(join(dir, 'cases', `${name}.sh`), lines.join('\n'));
      index.push({ name, cli, provider });
    }
  }
  writeFileSync(join(dir, 'index.json'), JSON.stringify(index, null, 2));
  console.log(`${index.length} cases in ${join(dir, 'cases')}`);
}

function check(dir: string, out: string): void {
  const index = JSON.parse(readFileSync(join(dir, 'index.json'), 'utf8')) as {
    name: string;
    cli: string;
    provider: string;
  }[];
  let failed = 0;
  for (const { name, cli, provider } of index) {
    const log = join(out, 'cases', `${name}.prompt.jsonl`);
    const entries = existsSync(log)
      ? readFileSync(log, 'utf8')
          .split('\n')
          .filter(Boolean)
          .map((line) => JSON.parse(line) as Record<string, unknown>)
      : [];
    const route = expectedRoute(cli, provider);
    const hit = entries.find((entry) => route.test(`${entry.method} ${entry.path}`));
    const elsewhere = entries
      .filter((entry) => entry.method === 'CONNECT' || entry.proxiedTo)
      .map((entry) => String(entry.proxiedTo));
    const keyIn = hit ? JSON.stringify(hit.keyIn) : '';
    const ok = hit !== undefined && (keyIn.length > 2 || String(hit.path).startsWith('/t/'));
    if (!ok) failed++;
    console.log(
      `${ok ? 'ok  ' : 'FAIL'} ${name.padEnd(26)} ${hit ? `${hit.method} ${hit.path} (token in ${keyIn || 'path'})` : `no ${route} among ${entries.map((e) => `${e.method} ${e.path ?? e.proxiedTo}`).join(', ') || 'no requests'}`}${elsewhere.length ? `; refused hosts: ${[...new Set(elsewhere)].join(', ')}` : ''}`
    );
  }
  console.log(`${index.length - failed}/${index.length} cases reached their route.`);
  if (failed) process.exitCode = 1;
}

const [command, dir, out] = process.argv.slice(2);
if (command === 'generate' && dir) await generate(dir);
else if (command === 'check' && dir && out) check(dir, out);
else {
  console.error('usage: gateway-plan-cases.ts generate <dir> | check <dir> <out>');
  process.exitCode = 2;
}
