import type { ModelProvider } from '../model-key-login';

/**
 * A model provider's key given to DeepSeek Harness through Switch (a
 * `model-key` login) runs it on that model provider instead of DeepSeek's own
 * API, through the pi-ai adapter dsh ships (`@deepseek-ai/dsh-llm-pi-ai`). The
 * key goes in the variable that provider reads, and the route (which model
 * provider, which model, which endpoint) in this one, as JSON; each session
 * and sign-in check turns it into a `--patch` overlay (`dshRoutePatch`).
 * Switch's own variable: dsh does not read it.
 */
export const DSH_LOGIN_ROUTE = 'SWITCH_DSH_LOGIN_ROUTE';

/**
 * Set (to `1`) when Switch gave DeepSeek Harness its login, a DeepSeek API key
 * or a model provider's key. dsh reads a key saved in its credentials file
 * (`$DSH_HOME/.credentials.yaml`) ahead of the environment, for every route,
 * so each session then points its credential store at a file of Switch's own
 * instead (`dshGivenLoginPatch`), and the given key wins. Switch's own
 * variable: dsh does not read it.
 */
export const DSH_GIVEN_LOGIN = 'SWITCH_DSH_GIVEN_LOGIN';

/**
 * The `--patch` overlay that moves dsh's credential store (its `credentials`
 * row, `dsh-credentials-local`) to `path`, which holds no saved key: the
 * person's own file is neither read nor changed, and a key in the
 * environment comes first. The store stays on, so what reads it still loads.
 */
export function dshGivenLoginPatch(path: string): string {
  return `- id: credentials\n  config:\n    path: ${JSON.stringify(path)}\n`;
}

/** The model providers DeepSeek Harness runs on with a key given through Switch, as offered. */
export const DSH_MODEL_PROVIDERS = ['anthropic', 'openai', 'amazon-bedrock'] as const;
export type DshModelProvider = (typeof DSH_MODEL_PROVIDERS)[number];

/**
 * The variable each model provider's key is read from. pi-ai's Bedrock route
 * finds its Bedrock API key the AWS SDK's own way (with `AWS_REGION`), so it
 * names none; the other two name theirs as `apiKeyEnv`.
 */
export const DSH_ROUTE_KEYS: Readonly<Record<DshModelProvider, string>> = {
  anthropic: 'ANTHROPIC_API_KEY',
  openai: 'OPENAI_API_KEY',
  'amazon-bedrock': 'AWS_BEARER_TOKEN_BEDROCK',
};

export function isDshModelProvider(provider: ModelProvider): provider is DshModelProvider {
  return (DSH_MODEL_PROVIDERS as readonly string[]).includes(provider);
}

/** Where a session's model requests go: a model provider, its model, and maybe another endpoint. */
export type DshLoginRoute = { provider: DshModelProvider; model: string; baseUrl?: string };

const PRINTABLE = /^[\x21-\x7e]+$/;

/**
 * The route in `DSH_LOGIN_ROUTE`: null when it is unset or blank (DeepSeek's
 * own route stands), `invalid` when it is not one this release writes.
 */
export function parseDshLoginRoute(text: string | undefined): DshLoginRoute | null | 'invalid' {
  if (!text?.trim()) return null;
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    return 'invalid';
  }
  if (typeof value !== 'object' || value === null) return 'invalid';
  const { provider, model, baseUrl } = value as Record<string, unknown>;
  if (
    typeof provider !== 'string' ||
    !(DSH_MODEL_PROVIDERS as readonly string[]).includes(provider)
  )
    return 'invalid';
  if (typeof model !== 'string' || !PRINTABLE.test(model)) return 'invalid';
  if (baseUrl !== undefined) {
    if (typeof baseUrl !== 'string' || provider === 'amazon-bedrock') return 'invalid';
    try {
      if (!/^https?:$/.test(new URL(baseUrl).protocol)) return 'invalid';
    } catch {
      return 'invalid';
    }
  }
  return {
    provider: provider as DshModelProvider,
    model,
    ...(typeof baseUrl === 'string' ? { baseUrl } : {}),
  };
}

/**
 * The `--patch` overlay that sends a session's model requests along `route`:
 * the pi-ai route with the one model (listing it means a model newer than
 * pi-ai's catalog still runs), and that route for the agent's default model
 * and for the ACP server, which has a model setting of its own (an overlay
 * naming only the default left every ACP turn on DeepSeek's route). An
 * OpenAI-compatible endpoint is spoken to with Chat Completions, which such
 * servers have; OpenAI's own keeps pi-ai's choice. No key is in it.
 */
export function dshRoutePatch(route: DshLoginRoute): string {
  const text = JSON.stringify;
  const lines = [
    '- id: llm-pi-ai',
    '  config:',
    '    providers:',
    `      ${text(route.provider)}:`,
    ...(route.provider === 'amazon-bedrock'
      ? []
      : [`        apiKeyEnv: ${text(DSH_ROUTE_KEYS[route.provider])}`]),
    ...(route.provider === 'openai' && route.baseUrl ? ['        api: openai-completions'] : []),
    ...(route.baseUrl ? [`        baseURL: ${text(route.baseUrl)}`] : []),
    '        models:',
    `          - id: ${text(route.model)}`,
  ];
  for (const id of ['agent-default-model', 'acp'])
    lines.push(
      `- id: ${id}`,
      '  config:',
      `    provider: ${text(route.provider)}`,
      `    model: ${text(route.model)}`
    );
  return `${lines.join('\n')}\n`;
}
