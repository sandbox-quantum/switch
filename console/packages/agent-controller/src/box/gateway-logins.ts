import {
  antigravityGatewayEnvironment,
  bedrockGeography,
  bedrockModelBoxRefusal,
  boxLoginMode,
  boxLoginRefusal,
  clineChatgptGatewayEnvironment,
  defaultModel,
  dshGatewayEnvironment,
  type GoogleCredentials,
  isApplicationProfileArn,
  MUSE_BASE_URL_ENV,
  type ModelKeyLogin,
  openCodeModelKeyAuth,
  openCodeModelKeyProviderOf,
  PROVIDER_RUNTIMES,
  parseBedrockLogin,
  parseModelKeyLogin,
  parseVertexLogin,
  piChatgptGatewayEnvironment,
  piOpenCodeGoEnvironment,
} from '@switch-console/agent-providers';
import type { GivenLogin } from '../sealed-logins';
import { type ChatgptTokenCache, parseChatgptSignIn } from './chatgpt-tokens';
import { VERTEX_GLOBAL } from './cloud-regions';
import { baseUrlWithToken, type GatewayRoute, upstreamFor } from './provider-gateway';
import { VertexTokens } from './vertex-tokens';

/**
 * Which given logins the provider gateway fronts, and how: the route the
 * gateway calls with the real credential, and the environment the agent's CLI
 * gets instead (a base URL on the gateway and its opaque token, never the
 * login). A login this returns null for is not gateway-backed, and hosted
 * boxes don't offer it.
 */
export type GatewayPlan = {
  route: GatewayRoute;
  /**
   * The CLI's environment for this login, given the gateway's endpoint and
   * the agent's token, and the agent's own state folder (`root`) for a CLI
   * that keeps a file beside its login there (Junie's home); absent for a
   * one-off sign-in check.
   */
  env: (endpoint: string, token: string, root?: string) => Record<string, string>;
  /**
   * What the CLI's environment depends on besides the token, for a login
   * whose environment varies within its kind (a model provider's key: which
   * model provider, model and region). Two revisions of one kind with the
   * same shape are swapped inside the gateway; another shape is a new
   * environment, so the agent's host starts again on it. Absent: the kind.
   */
  shape?: string;
  /**
   * Codex only: the configuration its sessions run with (TOML), which points
   * it at the gateway. Codex takes its base URL from configuration alone; it
   * reads neither `OPENAI_BASE_URL` nor, for a session, `OPENAI_API_KEY`.
   */
  codexConfig?: (endpoint: string) => string;
};

/** The token caches the plans share, one per kind of login that renews. */
export type LoginCaches = { vertex: VertexTokenCache; chatgpt: ChatgptTokenCache };

/**
 * The providers a box signs in through a browser (a runtime's
 * `box.browserSignIn`). A `gateway` provider's sign-in ends in a login
 * `gatewayPlanFor` fronts: Claude Code's in a setup token, Codex's in a
 * ChatGPT sign-in (the gateway renews it itself). A `kept` provider (Cursor,
 * Antigravity) reads its login only from its own files, so it is kept on the
 * box where the agents' CLI reads it (`kept-logins.ts`): for those the agents
 * hold the real login, a risk accepted because a box is one person's.
 */
export const BOX_BROWSER_SIGN_IN: readonly string[] = PROVIDER_RUNTIMES.filter(
  (runtime) => runtime.box?.browserSignIn === true
).map((runtime) => runtime.id);

/**
 * A host each box provider's browser sign-in reaches (`box.signInProxyHost`),
 * asked of the box's egress proxy before the sign-in starts. Each is on the
 * hosted egress lists (`ai-providers` or `provider-clis`), so the proxy
 * refuses a tunnel to it only for the login.
 */
export const SIGN_IN_PROXY_HOSTS: Readonly<Record<string, string>> = Object.fromEntries(
  PROVIDER_RUNTIMES.flatMap((runtime) =>
    runtime.box?.signInProxyHost ? [[runtime.id, runtime.box.signInProxyHost] as const] : []
  )
);
/** How often a sign-in asks the box's proxy again while it refuses the login (407). */
export const SIGN_IN_PROXY_RETRY_MS = 5_000;
/** How long a sign-in waits for the box's proxy to take its login. */
export const SIGN_IN_PROXY_WAIT_MS = 2 * 60_000;
/** How long one ask of the proxy may take. */
export const SIGN_IN_PROXY_ASK_MS = 10_000;

/** One `VertexTokens` per login revision, shared by every agent using it. */
export class VertexTokenCache {
  private readonly byKey = new Map<string, VertexTokens>();

  constructor(private readonly make: (login: GivenLogin) => VertexTokens = defaultTokens) {}

  for(login: GivenLogin): VertexTokens {
    const key = `${login.provider}:${login.revision}`;
    let tokens = this.byKey.get(key);
    if (!tokens) {
      tokens = this.make(login);
      // An older revision's tokens are never used again.
      for (const old of this.byKey.keys())
        if (old.startsWith(`${login.provider}:`)) this.byKey.delete(old);
      this.byKey.set(key, tokens);
    }
    return tokens;
  }

  /** The login was withdrawn: its cached access tokens go. */
  forget(provider: string): void {
    for (const key of [...this.byKey.keys()])
      if (key.startsWith(`${provider}:`)) {
        this.byKey.get(key)?.clear();
        this.byKey.delete(key);
      }
  }
}

function defaultTokens(login: GivenLogin): VertexTokens {
  return new VertexTokens(vertexCredentials(login));
}

/** The Google credentials a Vertex AI login mints its tokens from: Claude's `vertex` login, or a Vertex AI model key's service account. */
export function vertexCredentials(
  login: Pick<GivenLogin, 'kind' | 'credential'>
): GoogleCredentials {
  if (login.kind !== 'model-key') return parseVertexLogin(login.credential).credentials;
  const key = parseModelKeyLogin(login.credential);
  if (key.provider !== 'vertex')
    throw new Error('This model provider login is not a Vertex AI one.');
  return key.serviceAccount as GoogleCredentials;
}

/** The beta flag Anthropic takes an OAuth token (a Claude setup token) with. */
export const CLAUDE_OAUTH_BETA = 'oauth-2025-04-20';

/** The variables a CLI could sign in with, cleared so only the gateway's apply. */
const CLAUDE_CLEARED = {
  ANTHROPIC_API_KEY: '',
  ANTHROPIC_AUTH_TOKEN: '',
  CLAUDE_CODE_OAUTH_TOKEN: '',
  CLAUDE_CODE_USE_VERTEX: '',
  CLAUDE_CODE_USE_BEDROCK: '',
  AWS_BEARER_TOKEN_BEDROCK: '',
  GOOGLE_APPLICATION_CREDENTIALS: '',
};

/** The custom provider a box's Codex sessions use, named so it can't be taken for OpenAI's own. */
const CODEX_GATEWAY_PROVIDER = 'switch_gateway';

/**
 * Codex's configuration for a gateway-backed login: a Responses provider at
 * `baseUrl` whose key is the agent's opaque token in `OPENAI_API_KEY`. Put
 * before any table of the session's own configuration, so its keys stay at
 * the top level.
 */
export function codexGatewayConfig(baseUrl: string): string {
  return (
    `model_provider = ${JSON.stringify(CODEX_GATEWAY_PROVIDER)}\n` +
    `model_providers.${CODEX_GATEWAY_PROVIDER} = { name = "Switch provider gateway", ` +
    `base_url = ${JSON.stringify(baseUrl)}, env_key = "OPENAI_API_KEY", wire_api = "responses" }\n`
  );
}

/** The refresh token and account OpenCode is given: placeholders, as the gateway holds the real ones. */
const OPENCODE_PLACEHOLDER = 'switch-gateway';
/** Far enough ahead (2100) that OpenCode never tries to renew the sign-in itself. */
const OPENCODE_NEVER_EXPIRES = 4_102_444_800_000;

/**
 * OpenCode's environment for a gateway-backed ChatGPT sign-in: a ChatGPT
 * sign-in (`OPENCODE_AUTH_CONTENT`, which OpenCode reads in place of its
 * `auth.json`) whose access token is the agent's opaque token and which never
 * expires, and its `openai` provider's base URL on the gateway
 * (`OPENCODE_CONFIG_CONTENT`, over its other configuration), with OpenCode's
 * own free backend (OpenCode Zen) off, as the box image has it, so a session
 * never picks a model there. In ChatGPT mode
 * OpenCode shapes its calls for the ChatGPT backend and sends them to
 * `<baseURL>/responses`; it sends them to chatgpt.com instead only for a base
 * URL with `/v1/responses` in it, which this never has.
 */
export function openCodeGatewayEnv(baseUrl: string, token: string): Record<string, string> {
  return {
    OPENCODE_AUTH_CONTENT: openCodeGatewayAuth(token),
    OPENCODE_CONFIG_CONTENT: JSON.stringify({
      provider: { openai: { options: { baseURL: baseUrl } } },
      disabled_providers: ['opencode'],
    }),
  };
}

function openCodeGatewayAuth(token: string): string {
  return JSON.stringify({
    openai: {
      type: 'oauth',
      access: token,
      refresh: OPENCODE_PLACEHOLDER,
      expires: OPENCODE_NEVER_EXPIRES,
      accountId: OPENCODE_PLACEHOLDER,
    },
  });
}

/**
 * OpenCode's environment for a gateway-backed OpenCode Go key: its
 * `opencode-go` provider's key (`OPENCODE_AUTH_CONTENT`) is the agent's
 * opaque token, and its base URL the gateway (`OPENCODE_CONFIG_CONTENT`),
 * with OpenCode Zen off as above. OpenCode sends every model's calls to that
 * one base URL, and the gateway sends each on to its path on opencode.ai.
 */
export function openCodeGoGatewayEnv(baseUrl: string, token: string): Record<string, string> {
  return {
    OPENCODE_AUTH_CONTENT: openCodeGoGatewayAuth(token),
    OPENCODE_CONFIG_CONTENT: JSON.stringify({
      provider: { 'opencode-go': { options: { baseURL: baseUrl } } },
      disabled_providers: ['opencode'],
    }),
  };
}

function openCodeGoGatewayAuth(token: string): string {
  return JSON.stringify({ 'opencode-go': { type: 'api', key: token } });
}

/**
 * Whether `value` is exactly an OpenCode sign-in the gateway gives, for some
 * gateway token: this module's ChatGPT or OpenCode Go one, or a model
 * provider key's (`openCodeModelKeyAuth`).
 */
export function isOpenCodeGatewayAuth(
  value: string,
  isGatewayToken: (token: string) => boolean
): boolean {
  try {
    const parsed = JSON.parse(value) as Record<string, { access?: unknown; key?: unknown }>;
    const token = parsed.openai?.access ?? parsed['opencode-go']?.key;
    if (typeof token === 'string')
      return (
        isGatewayToken(token) &&
        (value === openCodeGatewayAuth(token) || value === openCodeGoGatewayAuth(token))
      );
    const ids = Object.keys(parsed);
    const modelProvider = ids.length === 1 ? openCodeModelKeyProviderOf(ids[0]!) : null;
    const key = modelProvider ? parsed[ids[0]!]?.key : undefined;
    return (
      modelProvider !== null &&
      typeof key === 'string' &&
      isGatewayToken(key) &&
      value === openCodeModelKeyAuth(modelProvider, key)
    );
  } catch {
    return false;
  }
}

/** What a Codex session signs in with: only the gateway's token. */
function codexEnv(token: string): Record<string, string> {
  return { OPENAI_API_KEY: token, CODEX_API_KEY: '' };
}

/** Vertex's API host for a region, or null for a region with no host of its own. */
export function vertexUpstream(project: string, region: string): string | null {
  try {
    return upstreamFor('vertex', { project, region });
  } catch {
    return null;
  }
}

/**
 * The gateway route for a Vertex AI login, a provider's own or a model key's:
 * the region's host, bound to the login's project and region, with the
 * access tokens minted from its credentials (one `VertexTokens` per login
 * revision). Null for a region with no Vertex host of its own.
 */
function vertexRoute(
  login: GivenLogin,
  where: { project: string; region: string },
  caches: LoginCaches
): GatewayRoute | null {
  const upstream = vertexUpstream(where.project, where.region);
  if (!upstream) return null;
  const tokens = caches.vertex.for(login);
  return {
    provider: 'vertex',
    upstream,
    credential: () => tokens.credential(),
    vertex: { project: where.project, region: where.region },
  };
}

/**
 * The providers whose CLI reaches Amazon Bedrock only through Bedrock's
 * Anthropic-shaped Mantle API, having no Bedrock client of its own (Qwen
 * Code): the gateway calls Mantle in the login's region, which must be one
 * Mantle runs in.
 */
const BEDROCK_THROUGH_MANTLE: readonly string[] = ['qwen'];

/**
 * The providers whose CLI changes its tool list within a conversation (Junie
 * re-picks its tools after a steer), on whose Bedrock route the gateway has
 * Bedrock drop a thinking block bound to the old list rather than refuse
 * every later call (`GatewayRoute.bedrock.dropMismatchedThinking`).
 */
const DROPS_MISMATCHED_THINKING: readonly string[] = ['junie'];

/**
 * A Bedrock route's binding: the login's region, and its model where that is
 * an application inference profile ARN there, the one ARN the gateway lets
 * its CLI name. Null for a model the box can't call (`bedrockModelBoxRefusal`).
 */
function bedrockBinding(
  region: string,
  model: string | undefined
): { region: string; profileArn?: string } | null {
  if (bedrockModelBoxRefusal(model, region) !== null) return null;
  return model !== undefined && isApplicationProfileArn(model, region)
    ? { region, profileArn: model }
    : { region };
}

/** A model key's credential as each model provider takes it: the header for Anthropic and OpenAI, the bare key where the route says where it goes. */
async function bareKey(key: string) {
  return { header: 'authorization', value: key };
}

/**
 * The gateway route for a model provider's key: its upstream (the region's
 * host for Bedrock, Mantle and Vertex AI, bound to that region and Vertex's
 * project) and the credential the gateway adds. Null for a region or project
 * the gateway has no host for.
 */
function modelKeyRoute(
  login: GivenLogin,
  key: ModelKeyLogin,
  caches: LoginCaches
): GatewayRoute | null {
  const upstream = (
    provider: Parameters<typeof upstreamFor>[0],
    where?: { project?: string; region: string }
  ) => {
    try {
      return upstreamFor(provider, where);
    } catch {
      return null;
    }
  };
  switch (key.provider) {
    case 'anthropic':
      return {
        provider: 'anthropic',
        upstream: upstreamFor('anthropic'),
        credential: async () => ({ header: 'x-api-key', value: key.key }),
      };
    case 'openai':
      return {
        provider: 'openai',
        upstream: upstreamFor('openai'),
        credential: async () => ({ header: 'authorization', value: `Bearer ${key.key}` }),
      };
    case 'google':
      return {
        provider: 'gemini',
        upstream: upstreamFor('gemini'),
        credential: () => bareKey(key.key),
      };
    case 'xai':
    case 'openrouter':
    case 'groq':
      return {
        provider: key.provider,
        upstream: upstreamFor(key.provider),
        credential: () => bareKey(key.key),
      };
    case 'amazon-bedrock': {
      const region = key.region ?? '';
      const provider = BEDROCK_THROUGH_MANTLE.includes(login.provider)
        ? 'bedrock-mantle'
        : 'bedrock';
      const host = upstream(provider, { region });
      const binding = provider === 'bedrock' ? bedrockBinding(region, key.model) : { region };
      const bedrock =
        binding && provider === 'bedrock' && DROPS_MISMATCHED_THINKING.includes(login.provider)
          ? { ...binding, dropMismatchedThinking: true as const }
          : binding;
      return host && bedrock
        ? { provider, upstream: host, credential: () => bareKey(key.key), bedrock }
        : null;
    }
    case 'vertex':
      return vertexRoute(login, key, caches);
  }
}

/**
 * A model provider's key (`model-key`) for a provider a box fronts it for
 * through the gateway (its `box.loginKinds` take `model-key` in `gateway`
 * mode: Goose, Pi, Qwen Code, Cline, Junie): only for a model provider the
 * box fronts for that provider (`box.modelProviders`, the verified matrix),
 * and never with an endpoint of the person's own. The gateway calls the model
 * provider with the key; the CLI is handed the environment its runtime makes
 * of the gateway as that model provider's endpoint and the agent's token as
 * the key (`gatewayModelKeyEnvironment`), so it never gets the key.
 */
function modelKeyPlan(login: GivenLogin, caches: LoginCaches): GatewayPlan | null {
  const runtime = PROVIDER_RUNTIMES.find((each) => each.id === login.provider);
  const box = runtime?.box;
  const environment = runtime?.gatewayModelKeyEnvironment;
  if (
    !box ||
    !box.loginKinds.includes('model-key') ||
    boxLoginMode(box, 'model-key') !== 'gateway' ||
    !environment
  )
    return null;
  const key = parseModelKeyLogin(login.credential);
  if (key.baseUrl !== undefined || !box.modelProviders.includes(key.provider)) return null;
  if (boxLoginRefusal(runtime, login) !== null) return null;
  const route = modelKeyRoute(login, key, caches);
  if (!route) return null;
  const project = key.provider === 'vertex' ? key.project : undefined;
  return {
    route,
    env: (endpoint, token, root) =>
      environment({
        provider: key.provider,
        endpoint,
        token,
        model: key.model,
        region: key.region,
        project,
        root,
      }),
    shape: JSON.stringify([
      'model-key',
      key.provider,
      key.model ?? '',
      key.region ?? '',
      project ?? '',
    ]),
  };
}

/**
 * Claude Code on Amazon Bedrock (`bedrock`): the gateway calls the runtime
 * host of the login's region with its Bedrock API key as a bearer token.
 * Claude Code runs in its Bedrock mode with AWS auth skipped, so it sends no
 * credential of its own, and its token travels in the base URL, as for
 * Vertex AI. Its model may be an application inference profile ARN in the
 * key's region, which the route names as the one ARN Claude Code may send.
 * Null for a region the gateway has no host for, or a model it won't call.
 */
function claudeBedrockPlan(login: GivenLogin): GatewayPlan | null {
  const parsed = parseBedrockLogin(login.credential);
  let upstream: string;
  try {
    upstream = upstreamFor('bedrock', { region: parsed.region });
  } catch {
    return null;
  }
  const bedrock = bedrockBinding(parsed.region, parsed.model);
  if (!bedrock) return null;
  return {
    route: {
      provider: 'bedrock',
      upstream,
      credential: () => bareKey(parsed.key),
      bedrock,
    },
    env: (endpoint, token) => ({
      ...CLAUDE_CLEARED,
      CLAUDE_CODE_USE_BEDROCK: '1',
      CLAUDE_CODE_SKIP_BEDROCK_AUTH: '1',
      AWS_REGION: parsed.region,
      ANTHROPIC_BEDROCK_BASE_URL: baseUrlWithToken(endpoint, token),
      // Left to itself on a box, where it can't list the account's inference
      // profiles, Claude Code takes `apac.` ones in all of Asia-Pacific.
      ANTHROPIC_MODEL: parsed.model ?? defaultModel('amazon-bedrock', parsed.region),
      ANTHROPIC_BEDROCK_REGION_PREFIX: bedrockGeography(parsed.region),
    }),
    shape: JSON.stringify(['bedrock', parsed.region, parsed.model ?? '']),
  };
}

export function gatewayPlanFor(login: GivenLogin, caches: LoginCaches): GatewayPlan | null {
  if (login.kind === 'model-key') return modelKeyPlan(login, caches);
  if (login.provider === 'claude' && login.kind === 'bedrock') return claudeBedrockPlan(login);
  if (login.provider === 'claude' && login.kind === 'api-key')
    return {
      route: {
        provider: 'anthropic',
        upstream: upstreamFor('anthropic'),
        credential: async () => ({ header: 'x-api-key', value: login.credential }),
      },
      env: (endpoint, token) => ({
        ...CLAUDE_CLEARED,
        ANTHROPIC_BASE_URL: endpoint,
        ANTHROPIC_API_KEY: token,
      }),
    };
  if (login.provider === 'claude' && login.kind === 'setup-token')
    return {
      route: {
        provider: 'anthropic',
        upstream: upstreamFor('anthropic'),
        credential: async () => ({ header: 'authorization', value: `Bearer ${login.credential}` }),
        anthropicBetas: [CLAUDE_OAUTH_BETA],
      },
      env: (endpoint, token) => ({
        ...CLAUDE_CLEARED,
        ANTHROPIC_BASE_URL: endpoint,
        ANTHROPIC_AUTH_TOKEN: token,
      }),
    };
  if (login.provider === 'claude' && login.kind === 'vertex') {
    const parsed = parseVertexLogin(login.credential);
    // A region with no Vertex host of its own isn't fronted, so isn't offered.
    const route = vertexRoute(login, parsed, caches);
    if (!route) return null;
    return {
      route,
      // Claude Code sends no Google credential of its own here, so its
      // token travels in the base URL.
      env: (endpoint, token) => ({
        ...CLAUDE_CLEARED,
        CLAUDE_CODE_USE_VERTEX: '1',
        CLAUDE_CODE_SKIP_VERTEX_AUTH: '1',
        ANTHROPIC_VERTEX_PROJECT_ID: parsed.project,
        CLOUD_ML_REGION: parsed.region,
        ANTHROPIC_VERTEX_BASE_URL: `${baseUrlWithToken(endpoint, token)}/v1`,
      }),
      shape: JSON.stringify(['vertex', parsed.project, parsed.region]),
    };
  }
  // Antigravity on Vertex AI: agy in its enterprise gateway mode, whose
  // Gemini API calls the gateway sends to the login's project at `global`,
  // the only location serving the models agy is given. A login in any other
  // region isn't fronted, so isn't offered.
  if (login.provider === 'antigravity' && login.kind === 'vertex') {
    const parsed = parseVertexLogin(login.credential);
    if (parsed.region !== VERTEX_GLOBAL) return null;
    const route = vertexRoute(login, parsed, caches);
    if (!route) return null;
    // Its environment names no project, so another project is the same
    // shape: the route is swapped under the same token, mid-turn calls and all.
    return {
      route,
      env: (endpoint, token) => antigravityGatewayEnvironment(endpoint, token),
    };
  }
  // Antigravity on a Gemini API key: agy in the same enterprise gateway mode,
  // whose Gemini API calls the gateway sends on to the Gemini API with the key.
  if (login.provider === 'antigravity' && login.kind === 'api-key')
    return {
      route: {
        provider: 'gemini',
        upstream: upstreamFor('gemini'),
        credential: () => bareKey(login.credential),
      },
      env: (endpoint, token) => antigravityGatewayEnvironment(endpoint, token),
    };
  if (login.provider === 'codex' && login.kind === 'api-key')
    return {
      route: {
        provider: 'openai',
        upstream: upstreamFor('openai'),
        credential: async () => ({ header: 'authorization', value: `Bearer ${login.credential}` }),
      },
      env: (_endpoint, token) => codexEnv(token),
      codexConfig: (endpoint) => codexGatewayConfig(`${endpoint}/v1`),
    };
  // A ChatGPT sign-in: the gateway renews it and calls Codex's ChatGPT backend.
  // A sign-in file holding anything else (an API key) isn't fronted.
  if (
    login.provider === 'codex' &&
    login.kind === 'auth-json' &&
    parseChatgptSignIn(login.credential)
  )
    return {
      route: chatgptRoute(login, caches),
      env: (_endpoint, token) => codexEnv(token),
      codexConfig: (endpoint) => codexGatewayConfig(`${endpoint}/backend-api/codex`),
    };
  // Pi's and Cline's ChatGPT sign-in, made with Codex's on the box: the same
  // tokens, backend and renewal. Pi sends a placeholder token of its own, so
  // its gateway token travels in its base URL.
  if (login.provider === 'pi' && login.kind === 'auth-json' && parseChatgptSignIn(login.credential))
    return {
      route: chatgptRoute(login, caches),
      env: (endpoint, token) =>
        piChatgptGatewayEnvironment(`${baseUrlWithToken(endpoint, token)}/backend-api`),
    };
  if (
    login.provider === 'cline' &&
    login.kind === 'auth-json' &&
    parseChatgptSignIn(login.credential)
  )
    return {
      route: chatgptRoute(login, caches),
      env: (endpoint, token) => clineChatgptGatewayEnvironment(endpoint, token),
    };
  // Pi on an OpenCode Go key: OpenCode Go's routes, under which Pi calls each
  // model's path at its one base URL, the gateway.
  if (login.provider === 'pi' && login.kind === 'api-key')
    return {
      route: openCodeGoRoute(login.credential),
      env: (endpoint, token) => piOpenCodeGoEnvironment(token, endpoint),
    };
  // An OpenCode Go key, sent in the header each route's SDK uses.
  if (login.provider === 'opencode' && login.kind === 'api-key')
    return {
      route: openCodeGoRoute(login.credential),
      env: (endpoint, token) => openCodeGoGatewayEnv(endpoint, token),
    };
  // Muse Code's Meta API key: the gateway holds META_API_KEY and calls
  // api.meta.ai; Muse's adapter passes SWITCH_MUSE_BASE_URL to `muse serve`
  // via `-c endpoint_transport.base_url=<url>` with the opaque token as
  // META_API_KEY, so the real key never enters the agents container.
  if (login.provider === 'muse' && login.kind === 'api-key')
    return {
      route: {
        provider: 'muse',
        upstream: upstreamFor('muse'),
        credential: () => bareKey(login.credential),
      },
      env: (endpoint, token) => ({
        META_API_KEY: token,
        [MUSE_BASE_URL_ENV]: `${endpoint}/v1`,
      }),
    };
  // A DeepSeek API key for DeepSeek Harness: the gateway calls DeepSeek's
  // Anthropic-shaped API and web tools with it, each route putting the key in
  // the header it takes.
  if (login.provider === 'deepseek-harness' && login.kind === 'api-key')
    return {
      route: {
        provider: 'deepseek',
        upstream: upstreamFor('deepseek'),
        credential: () => bareKey(login.credential),
      },
      env: (endpoint, token) => dshGatewayEnvironment(endpoint, token),
    };
  // OpenCode's ChatGPT sign-in: the same tokens, backend and renewal as Codex's.
  // No longer offered on a box, but one given before is still fronted.
  if (
    login.provider === 'opencode' &&
    login.kind === 'auth-json' &&
    parseChatgptSignIn(login.credential)
  )
    return {
      route: chatgptRoute(login, caches),
      env: (endpoint, token) => openCodeGatewayEnv(`${endpoint}/backend-api/codex`, token),
    };
  return null;
}

/** The gateway route for a ChatGPT sign-in: its backend, with the access token the gateway renews. */
function chatgptRoute(login: GivenLogin, caches: LoginCaches): GatewayRoute {
  const tokens = caches.chatgpt.for(login);
  return {
    provider: 'chatgpt',
    upstream: upstreamFor('chatgpt'),
    credential: () => tokens.credential(),
    rejected: (value) => tokens.rejected(value),
  };
}

/** The gateway route for an OpenCode Go key: each route sends it in its SDK's own header. */
function openCodeGoRoute(key: string): GatewayRoute {
  return {
    provider: 'opencode-go',
    upstream: upstreamFor('opencode-go'),
    credential: async () => ({ header: 'authorization', value: key }),
  };
}
