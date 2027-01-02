import { randomBytes } from 'node:crypto';
import { constants } from 'node:fs';
import { mkdir, mkdtemp, open, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { replaceFile } from '../host/replace-file';
import type { ModelProvider } from '../model-key-login';
import { defaultModel } from '../providers/default-models';
import type { GatewayModelKey } from '../providers/support';

/**
 * Junie on a Switch Cloud box, on a model provider's key the provider gateway
 * fronts. Junie's built-in providers (`JUNIE_<PROVIDER>_API_KEY` with
 * `JUNIE_LLM_PROVIDER`) take no base URL, and with one set its ACP sessions go
 * straight to the provider's own host, so neither is ever set here. Instead
 * Junie runs on a custom model profile, `$JUNIE_HOME/models/switch.json`,
 * whose base URL is the gateway's full route for the model provider, chosen
 * with `{"model": "custom:switch"}` in `$JUNIE_HOME/config.json`; for Amazon
 * Bedrock, on a `Bedrock` proxy in that `config.json` whose `api-url` is the
 * gateway. The login's environment carries the profile or proxy as JSON
 * (`JUNIE_GATEWAY_PROFILE`, `JUNIE_GATEWAY_PROXY`), and each launch writes it
 * into Junie's home (`prepareJunieGatewayHome`): the agent's own, or one of
 * the launch's own for a sign-in check. The profile reads the key, the
 * agent's gateway token, from `JUNIE_LITELLM_API_KEY`; Vertex AI's carries it
 * in the path, and the Bedrock proxy in its headers (Junie expands no
 * variable there), which is fine: it is a gateway token, never the key.
 * Checked with Junie 4289.3.
 */
export const JUNIE_GATEWAY_PROFILE = 'SWITCH_JUNIE_MODEL_PROFILE';
export const JUNIE_GATEWAY_PROXY = 'SWITCH_JUNIE_BEDROCK_PROXY';
/** The profile's name: Junie runs it as the model `custom:switch`. */
export const JUNIE_GATEWAY_MODEL = 'custom:switch';
const PROFILE_FILE = 'switch.json';
const PROXY_NAME = 'switch-bedrock';
/** The variable the profile names for its key, one Junie's host passes and that picks no built-in provider. */
const KEY_VARIABLE = 'JUNIE_LITELLM_API_KEY';

/** The Junie API types for each model provider's API on the gateway, and the route after the gateway's address. */
const PROFILES: Readonly<
  Partial<
    Record<
      ModelProvider,
      { apiType: string; route: (model: string) => string; perModel?: true; context: number }
    >
  >
> = {
  anthropic: { apiType: 'Anthropic', route: () => '/v1/messages', context: 200_000 },
  openai: { apiType: 'OpenAIResponses', route: () => '/v1/responses', context: 128_000 },
  // Junie POSTs to a Google profile's base URL as given: one URL per model.
  google: {
    apiType: 'Google',
    route: (model) => `/v1beta/models/${model}:generateContent`,
    perModel: true,
    context: 128_000,
  },
  xai: { apiType: 'OpenAICompletion', route: () => '/v1/chat/completions', context: 128_000 },
  openrouter: {
    apiType: 'OpenAICompletion',
    route: () => '/api/v1/chat/completions',
    context: 128_000,
  },
  groq: {
    apiType: 'OpenAICompletion',
    route: () => '/openai/v1/chat/completions',
    context: 128_000,
  },
};

/** The faster model beside `model`: Junie wants one, and it must be another model. */
function fasterModel(provider: ModelProvider, model: string, region?: string): string {
  const faster = defaultModel(provider, region, true);
  return faster === model ? defaultModel(provider, region) : faster;
}

/** A Vertex AI profile: Claude's rawPredict or Gemini's generateContent, the agent's token in the path. */
function vertexProfile(login: GatewayModelKey, model: string): Record<string, unknown> {
  const claude = model.startsWith('claude');
  const faster = claude
    ? fasterModel('anthropic', model)
    : fasterModel('vertex', model, login.region);
  const publisher = claude ? 'anthropic' : 'google';
  const method = claude ? 'rawPredict' : 'generateContent';
  const url = (id: string) =>
    `${login.endpoint}/t/${login.token}/v1/projects/${encodeURIComponent(login.project ?? '')}/locations/${login.region ?? ''}/publishers/${publisher}/models/${id}:${method}`;
  return {
    id: model,
    displayName: 'Switch provider gateway',
    apiType: claude ? 'Anthropic' : 'Google',
    baseUrl: url(model),
    maxContextLength: claude ? 200_000 : 128_000,
    ...(claude ? { extraBody: { anthropic_version: 'vertex-2023-10-16' } } : {}),
    fasterModel: { id: faster, baseUrl: url(faster) },
  };
}

/**
 * Junie's environment for `login` on a box: the profile or the Bedrock proxy
 * to write, the model that picks it, and the token where the profile reads
 * it. Never a `JUNIE_<PROVIDER>_API_KEY` or `JUNIE_LLM_PROVIDER`, and the
 * Junie API key, a service account and inline proxies blank, so nothing but
 * the profile is signed in with.
 */
export function junieGatewayEnvironment(login: GatewayModelKey): Record<string, string> {
  const model = login.model ?? defaultModel(login.provider, login.region);
  const base: Record<string, string> = {
    JUNIE_SERVICE_ACCOUNT_ID: '',
    JUNIE_SERVICE_ACCOUNT_SECRET: '',
    JUNIE_PROXY_CONFIG: '',
    ...(login.root ? { JUNIE_HOME: join(login.root, 'junie-home') } : {}),
  };
  if (login.provider === 'amazon-bedrock')
    return {
      JUNIE_API_KEY: '',
      ...base,
      [JUNIE_GATEWAY_PROXY]: JSON.stringify({
        name: PROXY_NAME,
        kind: 'Bedrock',
        'api-url': login.endpoint,
        'available-models': [model, fasterModel(login.provider, model, login.region)],
        headers: [`Authorization: Bearer ${login.token}`],
      }),
    };
  if (login.provider === 'vertex')
    return {
      JUNIE_API_KEY: '',
      ...base,
      JUNIE_MODEL: JUNIE_GATEWAY_MODEL,
      [JUNIE_GATEWAY_PROFILE]: JSON.stringify(vertexProfile(login, model)),
    };
  const shape = PROFILES[login.provider];
  if (!shape)
    throw new Error(`Junie can't be pointed at the provider gateway for ${login.provider}.`);
  const faster = fasterModel(login.provider, model, login.region);
  return {
    JUNIE_API_KEY: '',
    ...base,
    [KEY_VARIABLE]: login.token,
    JUNIE_MODEL: JUNIE_GATEWAY_MODEL,
    [JUNIE_GATEWAY_PROFILE]: JSON.stringify({
      id: model,
      displayName: 'Switch provider gateway',
      apiType: shape.apiType,
      baseUrl: `${login.endpoint}${shape.route(model)}`,
      apiKey: `\${${KEY_VARIABLE}}`,
      maxContextLength: shape.context,
      fasterModel: {
        id: faster,
        ...(shape.perModel ? { baseUrl: `${login.endpoint}${shape.route(faster)}` } : {}),
      },
    }),
  };
}

/**
 * The models Junie may run on the Amazon Bedrock login `env` carries (its
 * proxy's `available-models`: the login's model, then the faster one beside
 * it), or null for any other login.
 */
export function junieBedrockModels(env: Record<string, string>): readonly string[] | null {
  const proxy = env[JUNIE_GATEWAY_PROXY]?.trim();
  if (!proxy) return null;
  try {
    const parsed = JSON.parse(proxy) as { kind?: unknown; 'available-models'?: unknown };
    const models = parsed['available-models'];
    return parsed.kind === 'Bedrock' &&
      Array.isArray(models) &&
      models.every((model) => typeof model === 'string')
      ? (models as string[])
      : null;
  } catch {
    return null;
  }
}

/** Whether `env` runs Junie on a model provider login the gateway fronts. */
export function junieOnGateway(env: Record<string, string>): boolean {
  return Boolean(env[JUNIE_GATEWAY_PROFILE]?.trim() || env[JUNIE_GATEWAY_PROXY]?.trim());
}

async function readConfig(path: string): Promise<Record<string, unknown>> {
  try {
    const value = JSON.parse(await readFile(path, 'utf8')) as unknown;
    return value && typeof value === 'object' && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

/**
 * Writes `text` to `path` whole or not at all, private to this user: into a
 * fresh file beside it (never one already there, nor through a link), renamed
 * over it. A launch reading it meanwhile reads the old file or the new, never
 * half of one, and a file Junie made readable to others is replaced, not
 * kept with its permissions.
 */
async function writePrivate(path: string, text: string): Promise<void> {
  const temporary = `${path}.${randomBytes(6).toString('hex')}.switch-new`;
  const file = await open(
    temporary,
    constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL | (constants.O_NOFOLLOW ?? 0),
    0o600
  );
  try {
    try {
      await file.writeFile(text);
    } finally {
      await file.close();
    }
    await replaceFile(temporary, path);
  } catch (error) {
    await rm(temporary, { force: true });
    throw error;
  }
}

function object(text: string, name: string): Record<string, unknown> {
  const value = JSON.parse(text) as unknown;
  if (!value || typeof value !== 'object' || Array.isArray(value))
    throw new Error(`${name} is not a JSON object.`);
  return value as Record<string, unknown>;
}

/**
 * Writes the gateway's profile or Bedrock proxy that `env` carries into
 * Junie's home: `JUNIE_HOME` where the login names one (the agent's own), or
 * a folder of the launch's own otherwise (a sign-in check), removed by
 * `cleanup`. Only Switch's profile, proxy and choice in `config.json` change;
 * anything else Junie keeps there stays. Each file is replaced whole, private
 * to this user (`writePrivate`).
 * `env` comes back with `JUNIE_HOME` set and the JSON variables taken out.
 * Without either, `env` comes back as it is.
 */
export async function prepareJunieGatewayHome(
  env: Record<string, string>
): Promise<{ env: Record<string, string>; cleanup?: () => Promise<void> }> {
  if (!junieOnGateway(env)) return { env };
  const given = env.JUNIE_HOME?.trim();
  const home = given || (await mkdtemp(join(tmpdir(), 'switch-junie-')));
  const cleanup = given ? undefined : () => rm(home, { recursive: true, force: true });
  try {
    await mkdir(join(home, 'models'), { recursive: true, mode: 0o700 });
    const configPath = join(home, 'config.json');
    const config = await readConfig(configPath);
    const proxies = (Array.isArray(config.proxies) ? config.proxies : []).filter(
      (proxy) => (proxy as { name?: unknown } | null)?.name !== PROXY_NAME
    );
    const profile = env[JUNIE_GATEWAY_PROFILE]?.trim();
    const proxy = env[JUNIE_GATEWAY_PROXY]?.trim();
    const profilePath = join(home, 'models', PROFILE_FILE);
    if (proxy) {
      await rm(profilePath, { force: true });
      config.proxies = [...proxies, object(proxy, JUNIE_GATEWAY_PROXY)];
      config.provider = PROXY_NAME;
      if (config.model === JUNIE_GATEWAY_MODEL) delete config.model;
    } else if (profile) {
      await writePrivate(
        profilePath,
        JSON.stringify(object(profile, JUNIE_GATEWAY_PROFILE), null, 2)
      );
      if (proxies.length > 0) config.proxies = proxies;
      else delete config.proxies;
      if (config.provider === PROXY_NAME) delete config.provider;
      config.model = JUNIE_GATEWAY_MODEL;
    }
    await writePrivate(configPath, JSON.stringify(config, null, 2));
  } catch (error) {
    await cleanup?.();
    throw error;
  }
  const { [JUNIE_GATEWAY_PROFILE]: _profile, [JUNIE_GATEWAY_PROXY]: _proxy, ...rest } = env;
  return { env: { ...rest, JUNIE_HOME: home }, ...(cleanup ? { cleanup } : {}) };
}
