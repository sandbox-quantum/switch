import type { ModelKeyLogin, ModelProvider } from '../model-key-login';
import { defaultModel } from '../providers/default-models';

/**
 * OpenCode on a model provider's key (`model-key`): OpenCode's own provider
 * for that model provider, signed in with the key in its inline sign-in
 * (`OPENCODE_AUTH_CONTENT`, which OpenCode reads in place of its
 * `auth.json`), and its options and model in `OPENCODE_CONFIG_CONTENT`, over
 * its other configuration. Checked with OpenCode 1.19.6, the box image's.
 *
 * On a Switch Cloud box the provider gateway holds the key, and OpenCode is
 * given the gateway as that provider's endpoint and the agent's opaque token
 * as its key (`openCodeGatewayModelKeyEnvironment`), with OpenCode's own free
 * backend (OpenCode Zen) off, as the box image has it.
 *
 * - Anthropic: its `baseURL` (`<gateway>/v1`), the key sent as `x-api-key`;
 * - OpenRouter: its `baseURL` (`<gateway>/api/v1`), the key as a bearer token;
 * - Amazon Bedrock: its `endpoint` (the gateway) and `region`, the key (a
 *   Bedrock API key) as a bearer token, the model id percent-encoded;
 * - Vertex AI, on a box only: Gemini through Vertex AI's express mode
 *   (`google-vertex`, `baseURL` `<gateway>/v1/publishers/google`, the key in
 *   `x-goog-api-key`), which the gateway sends to the login's own project and
 *   region. OpenCode's Claude on Vertex AI (`google-vertex-anthropic`) takes
 *   a Google token only from a token exchange, which the gateway doesn't
 *   serve, so a Vertex AI login runs OpenCode's Gemini models only.
 */

/** OpenCode's provider id for each model provider it takes a key for. */
export const OPENCODE_MODEL_PROVIDERS: Readonly<Partial<Record<ModelProvider, string>>> = {
  anthropic: 'anthropic',
  openrouter: 'openrouter',
  'amazon-bedrock': 'amazon-bedrock',
  vertex: 'google-vertex',
};

/** The model providers OpenCode takes a key for on a machine of the person's own. */
export const OPENCODE_LOCAL_MODEL_PROVIDERS: readonly ModelProvider[] = [
  'anthropic',
  'openrouter',
  'amazon-bedrock',
];

/** The model providers the provider gateway fronts OpenCode's key for on a box. */
export const OPENCODE_BOX_MODEL_PROVIDERS: readonly ModelProvider[] = [
  'anthropic',
  'openrouter',
  'amazon-bedrock',
  'vertex',
];

/**
 * The model OpenCode runs a Vertex AI login on when the login names none: one
 * of its own catalogue's Gemini models on Vertex AI (OpenCode 1.19.6's has no
 * `gemini-2.5-pro` there), which Vertex AI serves. Left to itself, OpenCode
 * picked an image model.
 */
export const OPENCODE_VERTEX_DEFAULT_MODEL = 'gemini-3.1-pro-preview';

function openCodeProvider(provider: ModelProvider): string {
  const id = OPENCODE_MODEL_PROVIDERS[provider];
  if (!id) throw new Error(`OpenCode takes no ${provider} key.`);
  return id;
}

/** OpenCode's inline sign-in for one model provider's key: `{"<provider>":{"type":"api","key":…}}`. */
export function openCodeModelKeyAuth(provider: ModelProvider, key: string): string {
  return JSON.stringify({ [openCodeProvider(provider)]: { type: 'api', key } });
}

/** The model providers whose inline sign-in `openCodeModelKeyAuth` makes, by OpenCode's id. */
export function openCodeModelKeyProviderOf(id: string): ModelProvider | null {
  const entry = Object.entries(OPENCODE_MODEL_PROVIDERS).find(([, each]) => each === id);
  return entry ? (entry[0] as ModelProvider) : null;
}

/**
 * OpenCode's configuration for a model provider's login: its model, where the
 * login names one or the model provider needs one (Bedrock's region's
 * inference profile, `OPENCODE_VERTEX_DEFAULT_MODEL`), as `<provider>/<model>`,
 * also for its session titles, and the provider's own options.
 */
function openCodeModelKeyConfig(
  login: { provider: ModelProvider; model?: string | undefined; region?: string | undefined },
  options: Record<string, string>,
  zenOff: boolean
): string {
  const id = openCodeProvider(login.provider);
  const model =
    login.model ??
    (login.provider === 'amazon-bedrock'
      ? defaultModel(login.provider, login.region)
      : login.provider === 'vertex'
        ? OPENCODE_VERTEX_DEFAULT_MODEL
        : undefined);
  return JSON.stringify({
    ...(model ? { model: `${id}/${model}`, small_model: `${id}/${model}` } : {}),
    ...(Object.keys(options).length > 0 ? { provider: { [id]: { options } } } : {}),
    ...(zenOff ? { disabled_providers: ['opencode'] } : {}),
  });
}

/**
 * OpenCode's environment for a model provider's key on a machine of the
 * person's own: the key in its inline sign-in, which stands in for its
 * `auth.json`, so a sign-in already there is not used instead.
 */
export function openCodeModelKeyEnvironment(login: ModelKeyLogin): Record<string, string> {
  if (login.provider === 'vertex' || !OPENCODE_LOCAL_MODEL_PROVIDERS.includes(login.provider))
    throw new Error(`OpenCode takes no ${login.provider} key on a machine of your own.`);
  if (login.baseUrl !== undefined)
    throw new Error('OpenCode cannot be pointed at another endpoint for a model provider key.');
  return {
    OPENCODE_AUTH_CONTENT: openCodeModelKeyAuth(login.provider, login.key),
    OPENCODE_CONFIG_CONTENT: openCodeModelKeyConfig(
      login,
      login.provider === 'amazon-bedrock' ? { region: login.region ?? '' } : {},
      false
    ),
  };
}

/** OpenCode's environment for a model provider's key the provider gateway fronts on a box. */
export function openCodeGatewayModelKeyEnvironment(login: {
  provider: ModelProvider;
  endpoint: string;
  token: string;
  model?: string | undefined;
  region?: string | undefined;
}): Record<string, string> {
  const options: Record<string, string> =
    login.provider === 'anthropic'
      ? { baseURL: `${login.endpoint}/v1` }
      : login.provider === 'openrouter'
        ? { baseURL: `${login.endpoint}/api/v1` }
        : login.provider === 'amazon-bedrock'
          ? { region: login.region ?? '', endpoint: login.endpoint }
          : login.provider === 'vertex'
            ? { baseURL: `${login.endpoint}/v1/publishers/google` }
            : {};
  if (Object.keys(options).length === 0)
    throw new Error(`OpenCode can't be pointed at the provider gateway for ${login.provider}.`);
  return {
    OPENCODE_AUTH_CONTENT: openCodeModelKeyAuth(login.provider, login.token),
    OPENCODE_CONFIG_CONTENT: openCodeModelKeyConfig(login, options, true),
    // Never the box's own instance role.
    ...(login.provider === 'amazon-bedrock' ? { AWS_EC2_METADATA_DISABLED: 'true' } : {}),
  };
}
