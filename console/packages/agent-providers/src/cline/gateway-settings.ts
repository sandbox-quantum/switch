import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import type { ModelProvider } from '../model-key-login';
import type { GatewayModelKey } from '../providers/support';

/**
 * Cline on a Switch Cloud box, on a model provider's key the provider gateway
 * fronts. Cline's ACP mode takes an endpoint only from its saved provider
 * settings (`CLINE_PROVIDER_SETTINGS_PATH`), never from its environment, so
 * the login's environment carries the settings for that one provider
 * (`CLINE_GATEWAY_SETTINGS`, JSON), and each launch writes them into a
 * settings file of its own (`writeClineGatewaySettings`). The settings hold
 * the gateway's address and the model, never a key: Cline takes the key, here
 * the agent's gateway token, from `CLINE_API_KEY`. Checked with Cline 3.0.76.
 */
export const CLINE_GATEWAY_SETTINGS = 'SWITCH_CLINE_PROVIDER_SETTINGS';

/** Cline's id for each model provider (`CLINE_PROVIDER`, and its settings' `provider`). */
export const CLINE_PROVIDERS: Readonly<Record<ModelProvider, string>> = {
  anthropic: 'anthropic',
  openai: 'openai-native',
  google: 'gemini',
  openrouter: 'openrouter',
  'amazon-bedrock': 'bedrock',
  xai: 'xai',
  groq: 'groq',
  vertex: 'vertex',
};

/** The base URL Cline's client of each model provider is given, as it adds its own routes to it. */
const CLINE_GATEWAY_PATHS: Readonly<Partial<Record<ModelProvider, string>>> = {
  anthropic: '/v1',
  openai: '/v1',
  google: '/v1beta',
  xai: '/v1',
  openrouter: '/api/v1',
  groq: '/openai/v1',
};

/**
 * The settings of `login`'s provider in Cline's saved provider settings,
 * pointing it at the gateway. Bedrock takes the gateway as its runtime
 * endpoint, with its API-key (bearer) sign-in; every other model provider as
 * its base URL. Throws for one Cline can't be pointed at the gateway for.
 */
export function clineGatewaySettings(login: GatewayModelKey): Record<string, unknown> {
  const provider = CLINE_PROVIDERS[login.provider];
  const model = login.model ? { model: login.model } : {};
  if (login.provider === 'amazon-bedrock')
    return {
      provider,
      ...model,
      aws: { authentication: 'api-key', region: login.region ?? '', endpoint: login.endpoint },
    };
  const path = CLINE_GATEWAY_PATHS[login.provider];
  if (path === undefined)
    throw new Error(`Cline can't be pointed at the provider gateway for ${login.provider}.`);
  return { provider, ...model, baseUrl: `${login.endpoint}${path}` };
}

/** Cline's whole provider settings file for one provider's `settings`, in the shape Cline 3.0.76 saves. */
export function clineProviderSettingsFile(settings: Record<string, unknown>): string {
  const id = String(settings.provider);
  return JSON.stringify({
    version: 1,
    lastUsedProvider: id,
    modes: {},
    providers: {
      [id]: { settings, updatedAt: new Date(0).toISOString(), tokenSource: 'manual' },
    },
  });
}

/**
 * Where a launch with `CLINE_GATEWAY_SETTINGS` in `env` has Cline read its
 * provider settings: a file in `dir` (the launch's own folder, removed when
 * it ends), written private to this user. The variables to set, which name
 * it, or none when `env` carries no gateway settings.
 */
export async function writeClineGatewaySettings(
  dir: string,
  env: Record<string, string>
): Promise<Record<string, string>> {
  const text = env[CLINE_GATEWAY_SETTINGS]?.trim();
  if (!text) return {};
  const settings = JSON.parse(text) as unknown;
  if (!settings || typeof settings !== 'object' || Array.isArray(settings))
    throw new Error(`${CLINE_GATEWAY_SETTINGS} is not a JSON object.`);
  const path = join(dir, 'providers.json');
  await writeFile(path, clineProviderSettingsFile(settings as Record<string, unknown>), {
    mode: 0o600,
  });
  return { CLINE_PROVIDER_SETTINGS_PATH: path };
}

/**
 * Cline on a ChatGPT sign-in a Switch Cloud box's provider gateway holds: its
 * `openai-codex` provider at the gateway's ChatGPT backend, with the agent's
 * gateway token as its key (`CLINE_API_KEY`, sent as a bearer token). Its
 * settings hold no sign-in of Cline's own (`auth`), so Cline never renews
 * one: the gateway renews the real one. Cline picks the model. Checked with
 * Cline 3.0.76.
 */
export function clineChatgptGatewayEnvironment(
  endpoint: string,
  token: string
): Record<string, string> {
  return {
    CLINE_API_KEY: token,
    CLINE_PROVIDER: 'openai-codex',
    CLINE_MODEL: '',
    [CLINE_GATEWAY_SETTINGS]: JSON.stringify({
      provider: 'openai-codex',
      baseUrl: `${endpoint}/backend-api/codex`,
    }),
  };
}
