import type { ModelProvider } from '../model-key-login';

/**
 * Mistral Vibe on a model provider's key instead of a Mistral one: a provider
 * of Vibe's own config (`[[providers]]`, with its `api_base`, `api_style` and
 * the variable its key is read from) and one model on it, made the active
 * one. Vibe reads any setting from a `VIBE_` variable (`VIBE_PROVIDERS`,
 * `VIBE_MODELS` as JSON, `VIBE_ACTIVE_MODEL`), and that layer of its config
 * beats the person's own `config.toml`, so nothing is written to it. Checked
 * with Vibe 3.2.2: Anthropic's Messages API at `<api_base>/v1/messages`,
 * OpenAI's Chat Completions at `<api_base>/chat/completions`, and Claude on
 * Amazon Bedrock at `<api_base>/v1/messages` with the Bedrock API key in
 * `x-api-key`, where Bedrock's runtime host serves the Messages API under
 * `/anthropic`.
 */
export const VIBE_MODEL_PROVIDERS = ['anthropic', 'openai', 'amazon-bedrock'] as const;
export type VibeModelProvider = (typeof VIBE_MODEL_PROVIDERS)[number];

export function isVibeModelProvider(provider: ModelProvider): provider is VibeModelProvider {
  return (VIBE_MODEL_PROVIDERS as readonly string[]).includes(provider);
}

/** The variables a Vibe model route is given in: Switch's provider, its model, and that model made active. */
export const VIBE_ROUTE_VARIABLES = ['VIBE_PROVIDERS', 'VIBE_MODELS', 'VIBE_ACTIVE_MODEL'] as const;

/** What the provider and its model are called in Vibe's config. */
const SWITCH_PROVIDER = 'switch';

/** The variable each model provider's key is read from (the provider's `api_key_env_var`). */
export const VIBE_ROUTE_KEYS: Readonly<Record<VibeModelProvider, string>> = {
  anthropic: 'ANTHROPIC_API_KEY',
  openai: 'OPENAI_API_KEY',
  'amazon-bedrock': 'AWS_BEARER_TOKEN_BEDROCK',
};

const API_STYLES: Readonly<Record<VibeModelProvider, string>> = {
  anthropic: 'anthropic',
  openai: 'openai',
  'amazon-bedrock': 'bedrock-anthropic',
};

/** Each model provider's own endpoint, as Vibe's `api_base` takes it. */
export function vibeVendorApiBase(provider: VibeModelProvider, region?: string): string {
  if (provider === 'anthropic') return 'https://api.anthropic.com';
  if (provider === 'openai') return 'https://api.openai.com/v1';
  return `https://bedrock-runtime.${region ?? ''}.amazonaws.com/anthropic`;
}

/** No route: a Mistral key given after a model provider's leaves none behind in the agent's configuration. */
export const NO_VIBE_ROUTE: Readonly<Record<string, string>> = Object.fromEntries(
  VIBE_ROUTE_VARIABLES.map((name) => [name, ''])
);

/**
 * Vibe's environment for a route: the provider at `apiBase`, the model on it
 * made active, and the key in its own variable, every other route key and a
 * Mistral key blank, so the active model can't be signed in with another.
 */
export function vibeModelEnvironment(route: {
  provider: VibeModelProvider;
  key: string;
  model: string;
  apiBase: string;
  region?: string | undefined;
}): Record<string, string> {
  const keyVariable = VIBE_ROUTE_KEYS[route.provider];
  return {
    MISTRAL_API_KEY: '',
    ...Object.fromEntries(Object.values(VIBE_ROUTE_KEYS).map((name) => [name, ''])),
    [keyVariable]: route.key,
    VIBE_PROVIDERS: JSON.stringify([
      {
        name: SWITCH_PROVIDER,
        api_base: route.apiBase,
        api_key_env_var: keyVariable,
        api_style: API_STYLES[route.provider],
        backend: 'generic',
        ...(route.provider === 'amazon-bedrock' ? { region: route.region ?? '' } : {}),
      },
    ]),
    VIBE_MODELS: JSON.stringify([
      { name: route.model, provider: SWITCH_PROVIDER, alias: SWITCH_PROVIDER },
    ]),
    VIBE_ACTIVE_MODEL: SWITCH_PROVIDER,
  };
}
