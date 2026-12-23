import { createHash, randomBytes } from 'node:crypto';
import {
  createServer,
  type IncomingHttpHeaders,
  type IncomingMessage,
  type OutgoingHttpHeaders,
  type Server,
  type ServerResponse,
} from 'node:http';
import type { AddressInfo, Socket } from 'node:net';
import { Transform, type TransformCallback } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { isApplicationProfileArn } from '@switch-console/agent-providers';
import type { Logger } from '../log';
import { ChatgptRefreshRefused } from './chatgpt-tokens';
import {
  isBedrockRegion,
  isMantleRegion,
  isVertexRegion,
  VERTEX_GLOBAL,
  VERTEX_MULTI_REGIONS,
} from './cloud-regions';
import { proxiedUpstreamSend } from './proxy-transport';
import { TokenRefused } from './vertex-tokens';

/**
 * The provider gateway: what each managed agent's AI CLI uses as its provider
 * base URL, on a loopback port, with an opaque token minted here for each
 * agent (`swpg_…`).
 *
 * The real provider login never enters the agent's processes. The CLI sends
 * its opaque token where it would send the login; the gateway checks it,
 * swaps in the agent's real credential, and streams the call to the provider
 * and the answer back. A token works only for its own agent's login, only on
 * the routes that provider needs, and stops working the moment the login is
 * withdrawn. Nothing about a call is logged but the agent, the provider, the
 * route, the status, the size and the time: never a header value or a body.
 *
 * The same shape as the local relay (`relay.ts`), which does this for
 * Switch's own API.
 */

/** Every token the gateway mints starts with this. */
export const GATEWAY_TOKEN_PREFIX = 'swpg_';

/** `/t/<token>/<path>`: a base URL that carries the agent's token, for a CLI that sends none. */
const TOKEN_IN_PATH = /^\/t\/(swpg_[A-Za-z0-9_-]{20,})(\/.*)$/;

/** The base URL a CLI that sends no credential of its own is given. */
export function baseUrlWithToken(endpoint: string, token: string): string {
  return `${endpoint}/t/${token}`;
}

/**
 * The provider APIs the gateway fronts. `chatgpt` is Codex's ChatGPT backend;
 * `opencode-go` is OpenCode's subscription (OpenCode Go) on opencode.ai;
 * `deepseek` is DeepSeek's Anthropic-shaped API and its web tools, for
 * DeepSeek Harness;
 * `gemini` is the Gemini API; `bedrock` is Amazon Bedrock's runtime, on a
 * Bedrock API key, and `bedrock-mantle` its Anthropic-shaped Mantle API on the
 * same key.
 *
 * `xai`, `openrouter`, `groq`, `gemini`, `bedrock` and `bedrock-mantle` take
 * the login's bare key as their credential's value: each of their routes says
 * which header it goes in (`keyIn`), since Gemini's native and OpenAI-shaped
 * routes differ.
 */
export type GatewayProvider =
  | 'anthropic'
  | 'openai'
  | 'vertex'
  | 'chatgpt'
  | 'opencode-go'
  | 'xai'
  | 'openrouter'
  | 'groq'
  | 'gemini'
  | 'bedrock'
  | 'bedrock-mantle'
  | 'muse'
  | 'deepseek';

/** The headers a route adds upstream: the credential, and any headers bound to it. Never logged. */
export type GatewayCredential = { header: string; value: string; extra?: Record<string, string> };

/**
 * How one agent's calls reach its provider: where to, and the credential to
 * add. `credential` is asked on every call, so a login that refreshes (Vertex
 * access tokens) or changes is picked up without a new token for the agent.
 */
export type GatewayRoute = {
  provider: GatewayProvider;
  /**
   * The provider's API base, exactly as `upstreamFor` gives it, e.g.
   * `https://api.anthropic.com`. Anything else is refused by `mint`,
   * `register` and `update`.
   */
  upstream: string;
  /** The header to send and its value: never logged. */
  credential: () => Promise<GatewayCredential>;
  /**
   * For a credential that can be renewed: the provider refused `value` (401).
   * The call is sent once more with the credential asked again, so its body
   * is held in memory for that.
   */
  rejected?: (value: string) => Promise<void>;
  /** Vertex only: the one project and region this login may call. */
  vertex?: { project: string; region: string };
  /**
   * Bedrock and Bedrock Mantle only: the one region this login may call, and
   * for Bedrock the one application inference profile ARN it may name as a
   * model (the login's own model, in that region), which no other ARN may.
   * `dropMismatchedThinking`: Bedrock is asked to drop an earlier thinking
   * block bound to another conversation instead of refusing the call (see
   * `withMismatchedThinkingDropped`), for a CLI whose tool list changes
   * within a conversation (Junie, after a steer).
   */
  bedrock?: { region: string; profileArn?: string; dropMismatchedThinking?: true };
  /**
   * Anthropic only: `anthropic-beta` flags the login needs, added to those
   * the CLI sends. A Claude setup token is an OAuth token, which Anthropic
   * takes only with `oauth-2025-04-20`, and Claude Code sends that flag for
   * its own OAuth variable but not for `ANTHROPIC_AUTH_TOKEN`.
   */
  anthropicBetas?: readonly string[];
};

export type GatewayLimits = {
  /** A request body larger than this is refused (413). */
  maxBodyBytes: number;
  /** Calls in flight for one agent at once; past it, 429. */
  maxConcurrentPerAgent: number;
  /** Calls one agent may start in any 60 s; past it, 429. */
  maxPerMinutePerAgent: number;
  /** An upstream call idle this long, either way, is ended. */
  idleTimeoutMs: number;
  /**
   * A kept-alive call (`AllowedRoute.keepsAlive`) the provider hasn't
   * answered within this long is answered `200` as an event stream at once,
   * with a comment every `sseKeepaliveEveryMs` until the provider answers.
   */
  sseKeepaliveAfterMs: number;
  sseKeepaliveEveryMs: number;
};

export const DEFAULT_GATEWAY_LIMITS: GatewayLimits = {
  maxBodyBytes: 32 * 1024 * 1024,
  maxConcurrentPerAgent: 8,
  maxPerMinutePerAgent: 240,
  idleTimeoutMs: 5 * 60 * 1000,
  // agy gives up on a streamed call whose answer's headers haven't come in 60 s.
  sseKeepaliveAfterMs: 45 * 1000,
  sseKeepaliveEveryMs: 15 * 1000,
};

/** Sends one request upstream; replaced in tests. */
export type UpstreamSend = (
  url: URL,
  options: { method: string; headers: OutgoingHttpHeaders; timeoutMs: number }
) => Promise<{
  request: NodeJS.WritableStream & { destroy(error?: Error): void };
  response: Promise<IncomingMessage>;
}>;

export type GatewayDeps = {
  log: Logger;
  limits?: Partial<GatewayLimits>;
  send?: UpstreamSend;
  now?: () => number;
};

/**
 * One route a provider's CLI may call. `to` is the upstream path, when it
 * isn't the path called, from the match and the agent's route; null refuses
 * the call. `keyIn` is where the route sends the login's key, when the
 * provider takes it in a header of the route's own (the route's credential is
 * then the bare key): `authorization` as a bearer token. `projectInPath`: the
 * path's first two groups are a Vertex project and region, held to the
 * login's. `keepsAlive`: whether a call's streamed answer is kept alive while
 * the provider is slow to start it (`GatewayLimits.sseKeepaliveAfterMs`), for
 * a CLI that gives up on an answer whose headers are slow to come; the call
 * then asks the provider for an answer that isn't compressed, as the headers
 * sent first say none is.
 */
type AllowedRoute = {
  method: string;
  path: RegExp;
  name: string;
  to?: (match: RegExpExecArray, route: GatewayRoute) => string | null;
  keyIn?: 'authorization' | 'x-api-key' | 'x-goog-api-key';
  projectInPath?: true;
  /**
   * An encoded `/` may come in the path, in the model id: one the route's
   * `to` lets through only as the login's own application inference profile
   * ARN (`GatewayRoute.bedrock.profileArn`). Every other route refuses one.
   */
  profileArnInPath?: true;
  keepsAlive?: (match: RegExpExecArray, query: URLSearchParams) => boolean;
};

/** OpenCode Go's API on opencode.ai, under which each model's SDK has its own path. */
const OPENCODE_GO = '/inference/go';

/** A Gemini model's name in a path, as in `models/gemini-2.5-pro:generateContent`. */
const MODEL_ID = '[A-Za-z0-9][A-Za-z0-9._-]{0,127}';

/** A Gemini model's method (`match[1]`, `match[2]`) at the Vertex login's own project and region. */
function geminiAtLoginsVertex(match: RegExpExecArray, route: GatewayRoute): string | null {
  return route.vertex
    ? `/v1/projects/${encodeURIComponent(route.vertex.project)}/locations/${route.vertex.region}/publishers/google/models/${match[1]}:${match[2]}`
    : null;
}

/** The routes each provider's CLI needs, and nothing else. */
const ROUTES: Record<GatewayProvider, AllowedRoute[]> = {
  anthropic: [
    { method: 'POST', path: /^\/v1\/messages$/, name: 'messages' },
    { method: 'POST', path: /^\/v1\/messages\/count_tokens$/, name: 'count_tokens' },
    { method: 'GET', path: /^\/v1\/models$/, name: 'models' },
    // Hermes takes an Anthropic base URL only on Anthropic's own hosts or
    // under `/anthropic`, so it is given the gateway's `/anthropic`.
    {
      method: 'POST',
      path: /^\/anthropic\/v1\/messages$/,
      name: 'messages',
      to: () => '/v1/messages',
    },
  ],
  openai: [
    { method: 'POST', path: /^\/v1\/responses$/, name: 'responses' },
    { method: 'POST', path: /^\/v1\/chat\/completions$/, name: 'chat_completions' },
    { method: 'GET', path: /^\/v1\/models$/, name: 'models' },
  ],
  vertex: [
    {
      method: 'POST',
      path: /^\/v1\/projects\/([^/]+)\/locations\/([^/]+)\/publishers\/anthropic\/models\/[^/]+:(streamRawPredict|rawPredict|countTokens)$/,
      name: 'vertex_predict',
      projectInPath: true,
    },
    // Gemini on Vertex: Google's SDKs call `v1beta1` by default, others `v1`.
    {
      method: 'POST',
      path: new RegExp(
        `^/v1(?:beta1)?/projects/([^/]+)/locations/([^/]+)/publishers/google/models/${MODEL_ID}:(generateContent|streamGenerateContent|countTokens)$`
      ),
      name: 'vertex_generate_content',
      projectInPath: true,
    },
    // Gemini on Vertex as Pi calls it (express mode): no project or region in
    // the path, so it goes to the login's own.
    {
      method: 'POST',
      path: new RegExp(
        `^/v1/publishers/google/models/(${MODEL_ID}):(generateContent|streamGenerateContent)$`
      ),
      name: 'vertex_express_generate_content',
      to: geminiAtLoginsVertex,
    },
    // Gemini on Vertex as Antigravity calls it in agy's enterprise gateway
    // mode: the Gemini API's paths, sent to the login's own project and
    // region. agy gives up on a streamed answer whose headers take 60 s,
    // which a long context can, so a slow one is kept alive.
    {
      method: 'POST',
      path: new RegExp(`^/v1beta/models/(${MODEL_ID}):(generateContent|streamGenerateContent)$`),
      name: 'vertex_gemini_api',
      to: geminiAtLoginsVertex,
      keepsAlive: (match, query) =>
        match[2] === 'streamGenerateContent' && query.get('alt') === 'sse',
    },
  ],
  chatgpt: [
    { method: 'POST', path: /^\/backend-api\/codex\/responses$/, name: 'responses' },
    { method: 'POST', path: /^\/backend-api\/codex\/responses\/compact$/, name: 'compact' },
  ],
  // OpenCode sends every model's calls to the one base URL it is given, each
  // with its SDK's own suffix and key header; OpenCode Go serves each SDK
  // under a path of its own.
  'opencode-go': [
    {
      method: 'POST',
      path: /^\/chat\/completions$/,
      name: 'chat_completions',
      to: () => `${OPENCODE_GO}/openai/v1/chat/completions`,
      keyIn: 'authorization',
    },
    {
      method: 'POST',
      path: /^\/responses$/,
      name: 'responses',
      to: () => `${OPENCODE_GO}/openai/v1/responses`,
      keyIn: 'authorization',
    },
    {
      method: 'POST',
      path: /^\/messages$/,
      name: 'messages',
      to: () => `${OPENCODE_GO}/anthropic/v1/messages`,
      keyIn: 'x-api-key',
    },
    // Pi's Anthropic SDK adds `/v1` to the base URL it is given.
    {
      method: 'POST',
      path: /^\/v1\/messages$/,
      name: 'messages',
      to: () => `${OPENCODE_GO}/anthropic/v1/messages`,
      keyIn: 'x-api-key',
    },
    {
      method: 'POST',
      path: /^\/models\/([A-Za-z0-9._-]+):(streamGenerateContent|generateContent)$/,
      name: 'generate_content',
      to: (match) => `${OPENCODE_GO}/google/v1beta/models/${match[1]}:${match[2]}`,
      keyIn: 'x-goog-api-key',
    },
    {
      method: 'GET',
      path: /^\/models$/,
      name: 'models',
      to: () => `${OPENCODE_GO}/v1/models`,
      keyIn: 'authorization',
    },
  ],
  xai: [
    {
      method: 'POST',
      path: /^\/v1\/chat\/completions$/,
      name: 'chat_completions',
      keyIn: 'authorization',
    },
    { method: 'POST', path: /^\/v1\/responses$/, name: 'responses', keyIn: 'authorization' },
    { method: 'GET', path: /^\/v1\/models$/, name: 'models', keyIn: 'authorization' },
  ],
  openrouter: [
    {
      method: 'POST',
      path: /^\/api\/v1\/chat\/completions$/,
      name: 'chat_completions',
      keyIn: 'authorization',
    },
    { method: 'GET', path: /^\/api\/v1\/models$/, name: 'models', keyIn: 'authorization' },
    // The models the key's account may use, which Pi asks for with the key.
    {
      method: 'GET',
      path: /^\/api\/v1\/models\/user$/,
      name: 'models_user',
      keyIn: 'authorization',
    },
    // OpenRouter's Anthropic-shaped API, which takes the key as a bearer
    // token. Pi calls it with its one OpenRouter base URL (`…/api/v1`) and
    // the Anthropic SDK's own `/v1/messages` after it.
    {
      method: 'POST',
      path: /^\/api\/v1\/messages$/,
      name: 'messages',
      keyIn: 'authorization',
    },
    {
      method: 'POST',
      path: /^\/api\/v1\/v1\/messages$/,
      name: 'messages',
      to: () => '/api/v1/messages',
      keyIn: 'authorization',
    },
  ],
  groq: [
    {
      method: 'POST',
      path: /^\/openai\/v1\/chat\/completions$/,
      name: 'chat_completions',
      keyIn: 'authorization',
    },
    { method: 'GET', path: /^\/openai\/v1\/models$/, name: 'models', keyIn: 'authorization' },
  ],
  // The Gemini API: its native routes take the key in `x-goog-api-key`, its
  // OpenAI-shaped ones as a bearer token. Antigravity calls the native routes
  // in agy's enterprise gateway mode, and gives up on a streamed answer whose
  // headers take 60 s, so a slow one is kept alive, as on Vertex AI.
  gemini: [
    {
      method: 'POST',
      path: new RegExp(
        `^/v1beta/models/${MODEL_ID}:(generateContent|streamGenerateContent|countTokens)$`
      ),
      name: 'generate_content',
      keyIn: 'x-goog-api-key',
      keepsAlive: (match, query) =>
        match[1] === 'streamGenerateContent' && query.get('alt') === 'sse',
    },
    { method: 'GET', path: /^\/v1beta\/models$/, name: 'models', keyIn: 'x-goog-api-key' },
    {
      method: 'POST',
      path: /^\/v1beta\/openai\/chat\/completions$/,
      name: 'openai_chat_completions',
      keyIn: 'authorization',
    },
    {
      method: 'GET',
      path: /^\/v1beta\/openai\/models$/,
      name: 'openai_models',
      keyIn: 'authorization',
    },
  ],
  // Bedrock's runtime on its region's host. A model or inference profile id
  // (`anthropic.claude-…-v1:0`, `eu.anthropic.claude-…-v1:0`) comes as it is
  // or percent-encoded (`…-v1%3A0`, as Goose, Pi and Cline send it), is
  // checked decoded, and goes on encoded. An ARN, with its `/`, is forwarded
  // only when it is the login's own application inference profile
  // (`GatewayRoute.bedrock.profileArn`), which Claude Code sends encoded as its
  // model id; any other encoded `/`, and every encoded `\`, is refused.
  // `count-tokens` is free: Claude Code counts a conversation's tokens with it.
  bedrock: [
    {
      method: 'POST',
      path: /^\/model\/([^/]{1,768})\/(converse|converse-stream|invoke|invoke-with-response-stream|count-tokens)$/,
      name: 'bedrock_runtime',
      to: (match, route) => {
        const id = bedrockModelId(match[1]!, route.bedrock?.profileArn);
        return id === null ? null : `/model/${encodeURIComponent(id)}/${match[2]}`;
      },
      keyIn: 'authorization',
      profileArnInPath: true,
    },
    // Claude's Messages API, which the runtime host serves under `/anthropic`:
    // Mistral Vibe's Bedrock provider, the model named in the body.
    {
      method: 'POST',
      path: /^\/anthropic\/v1\/messages$/,
      name: 'bedrock_messages',
      keyIn: 'authorization',
    },
  ],
  // Bedrock's Mantle API, Anthropic-shaped, on its region's host: for Qwen,
  // which has no Bedrock client of its own.
  'bedrock-mantle': [
    {
      method: 'POST',
      path: /^\/anthropic\/v1\/messages$/,
      name: 'messages',
      keyIn: 'authorization',
    },
  ],
  // Meta's Muse Code API on api.meta.ai: its model catalog at the origin root
  // (`/muse-code/models`), Responses API under `/v1`, built-in search, and the
  // config and page-open calls its 1.4.28 binary names on the same origin.
  // Telemetry and feedback stay refused: telemetry goes to api.meta.ai itself
  // whatever the base URL, and Switch turns it off (`muse-adapter.ts`).
  muse: [
    { method: 'POST', path: /^\/v1\/responses$/, name: 'responses', keyIn: 'authorization' },
    {
      method: 'POST',
      path: /^\/v1\/responses\/input_tokens$/,
      name: 'input_tokens',
      keyIn: 'authorization',
    },
    { method: 'GET', path: /^\/muse-code\/models$/, name: 'models', keyIn: 'authorization' },
    { method: 'GET', path: /^\/v1\/models$/, name: 'v1_models', keyIn: 'authorization' },
    { method: 'POST', path: /^\/muse-code\/search$/, name: 'search', keyIn: 'authorization' },
    { method: 'GET', path: /^\/muse-code\/config$/, name: 'config', keyIn: 'authorization' },
    {
      method: 'POST',
      path: /^\/muse-code\/browser_open$/,
      name: 'browser_open',
      keyIn: 'authorization',
    },
  ],
  // DeepSeek's API for DeepSeek Harness: Anthropic's Messages API under
  // `/anthropic`, with the Files API it puts a turn's images in, the key in
  // `x-api-key`; and its web search and fetch tools, the key as a bearer token.
  deepseek: [
    {
      method: 'POST',
      path: /^\/anthropic\/v1\/messages$/,
      name: 'messages',
      keyIn: 'x-api-key',
    },
    { method: 'POST', path: /^\/anthropic\/v1\/files$/, name: 'files', keyIn: 'x-api-key' },
    { method: 'GET', path: /^\/anthropic\/v1\/files$/, name: 'files', keyIn: 'x-api-key' },
    {
      method: 'GET',
      path: /^\/anthropic\/v1\/files\/[A-Za-z0-9_-]{1,128}$/,
      name: 'file',
      keyIn: 'x-api-key',
    },
    {
      method: 'DELETE',
      path: /^\/anthropic\/v1\/files\/[A-Za-z0-9_-]{1,128}$/,
      name: 'file',
      keyIn: 'x-api-key',
    },
    { method: 'POST', path: /^\/v1\/tools\/search$/, name: 'search', keyIn: 'authorization' },
    { method: 'POST', path: /^\/v1\/tools\/fetch$/, name: 'fetch', keyIn: 'authorization' },
  ],
};

/** A Bedrock model or inference profile id, decoded: letters, digits, `.`, `_`, `-` and `:`. */
const BEDROCK_MODEL_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$/;

/**
 * The model id in a Bedrock path, decoded once and checked: a model or
 * inference profile id, or exactly the login's own application inference
 * profile ARN (`profileArn`). Null for anything else.
 */
function bedrockModelId(segment: string, profileArn: string | undefined): string | null {
  let id: string;
  try {
    id = decodeURIComponent(segment);
  } catch {
    return null;
  }
  if (profileArn !== undefined && id === profileArn) return id;
  return BEDROCK_MODEL_ID.test(id) ? id : null;
}

/** The one host each provider's calls may go to. Vertex's and Bedrock's depend on the login's region. */
const PROVIDER_HOSTS: Record<
  Exclude<GatewayProvider, 'vertex' | 'bedrock' | 'bedrock-mantle'>,
  string
> = {
  anthropic: 'api.anthropic.com',
  openai: 'api.openai.com',
  chatgpt: 'chatgpt.com',
  'opencode-go': 'opencode.ai',
  xai: 'api.x.ai',
  openrouter: 'openrouter.ai',
  groq: 'api.groq.com',
  gemini: 'generativelanguage.googleapis.com',
  muse: 'api.meta.ai',
  deepseek: 'api.deepseek.com',
};

/**
 * The only upstream a provider's route may name: https, on that provider's
 * host, with no port, path or user. For Vertex, the host of the login's own
 * region (`VERTEX_REGIONS`), the multi-region's for `us` and `eu`
 * (`VERTEX_MULTI_REGIONS`), and the global host for `global`; for Bedrock,
 * the runtime host of the login's own region (`BEDROCK_REGIONS`), and for
 * Bedrock Mantle its Mantle host (`MANTLE_REGIONS`).
 */
export function upstreamFor(
  provider: GatewayProvider,
  where?: { project?: string; region: string }
): string {
  if (provider === 'bedrock') {
    if (!where) throw new Error('A Bedrock route needs its region.');
    if (!isBedrockRegion(where.region)) throw new Error('This is not an Amazon Bedrock region.');
    return `https://bedrock-runtime.${where.region}.amazonaws.com`;
  }
  if (provider === 'bedrock-mantle') {
    if (!where) throw new Error('A Bedrock Mantle route needs its region.');
    if (!isMantleRegion(where.region))
      throw new Error('This is not a region where Bedrock Mantle runs.');
    return `https://bedrock-mantle.${where.region}.api.aws`;
  }
  if (provider !== 'vertex') return `https://${PROVIDER_HOSTS[provider]}`;
  if (!where?.project) throw new Error('A Vertex route needs its project and region.');
  if (!isVertexRegion(where.region)) throw new Error('This is not a Vertex AI region.');
  if (where.region === VERTEX_GLOBAL) return 'https://aiplatform.googleapis.com';
  if (VERTEX_MULTI_REGIONS.includes(where.region))
    return `https://aiplatform.${where.region}.rep.googleapis.com`;
  return `https://${where.region}-aiplatform.googleapis.com`;
}

function checkRoute(route: GatewayRoute): void {
  const bedrock = route.provider === 'bedrock' || route.provider === 'bedrock-mantle';
  if ((route.vertex && route.provider !== 'vertex') || (route.bedrock && !bedrock))
    throw new Error(`A ${route.provider} route is bound to no project or region.`);
  if (route.anthropicBetas && route.provider !== 'anthropic')
    throw new Error(`A ${route.provider} route takes no Anthropic beta flags.`);
  const where = bedrock ? route.bedrock : route.vertex;
  if (route.upstream !== upstreamFor(route.provider, where))
    throw new Error(`The provider gateway sends ${route.provider} calls only to its own API host.`);
  const arn = route.bedrock?.profileArn;
  if (
    arn !== undefined &&
    (route.provider !== 'bedrock' || !isApplicationProfileArn(arn, route.bedrock!.region))
  )
    throw new Error(
      'A Bedrock route names only an application inference profile ARN in its own region.'
    );
}

/**
 * The request headers passed on, for each provider: what its CLI needs for
 * the call to work, and nothing else. Everything not listed is dropped, so
 * nothing the agent sets can choose another account, organisation, project or
 * billing target (`openai-organization`, `openai-project`,
 * `x-goog-user-project`), and no credential or cookie gets through.
 */
const COMMON_REQUEST = [
  'accept',
  'accept-encoding',
  'content-length',
  'content-type',
  'user-agent',
];
const REQUEST_HEADERS: Record<GatewayProvider, ReadonlySet<string>> = {
  anthropic: new Set([...COMMON_REQUEST, 'anthropic-version', 'anthropic-beta', 'x-app']),
  openai: new Set([...COMMON_REQUEST, 'openai-beta', 'originator', 'session_id']),
  // Google's SDKs (and agy) describe themselves in `x-goog-api-client`; `x-goog-user-project` stays out.
  vertex: new Set([
    ...COMMON_REQUEST,
    'anthropic-version',
    'anthropic-beta',
    'x-app',
    'x-goog-api-client',
  ]),
  // What Codex sends its backend about the session and the request's shape;
  // the account (`chatgpt-account-id`) is the login's, added upstream. Pi
  // compresses its request body with zstd, which the backend takes.
  chatgpt: new Set([
    ...COMMON_REQUEST,
    'content-encoding',
    'openai-beta',
    'originator',
    'session_id',
    'session-id',
    'thread-id',
    'version',
    'x-client-request-id',
    'x-openai-internal-codex-responses-lite',
  ]),
  // The Anthropic SDK's version and features, for OpenCode Go's Anthropic-shaped models.
  'opencode-go': new Set([...COMMON_REQUEST, 'anthropic-version', 'anthropic-beta']),
  xai: new Set(COMMON_REQUEST),
  // OpenRouter's app attribution (the app's site, name and categories), nothing
  // about an account; the session a call belongs to (Pi's `x-session-id`),
  // which OpenRouter groups a session's calls by; and the Anthropic SDK's
  // version and features, for its Anthropic-shaped route.
  openrouter: new Set([
    ...COMMON_REQUEST,
    'http-referer',
    'x-title',
    'x-openrouter-categories',
    'x-session-id',
    'anthropic-version',
    'anthropic-beta',
  ]),
  groq: new Set(COMMON_REQUEST),
  // Google's SDKs describe themselves in `x-goog-api-client`; `x-goog-user-project` stays out.
  gemini: new Set([...COMMON_REQUEST, 'x-goog-api-client']),
  // How the answer is streamed and served, and the AWS SDKs' own request ids;
  // never a SigV4 header, a session token or a guardrail of the agent's choosing.
  // The Anthropic SDK's version and features, for the Messages route.
  bedrock: new Set([
    ...COMMON_REQUEST,
    'anthropic-version',
    'anthropic-beta',
    'x-amzn-bedrock-accept',
    'x-amzn-bedrock-trace',
    'x-amzn-bedrock-performanceconfig-latency',
    'x-amzn-bedrock-service-tier',
    'amz-sdk-invocation-id',
    'amz-sdk-request',
    'x-amz-user-agent',
  ]),
  'bedrock-mantle': new Set([...COMMON_REQUEST, 'anthropic-version', 'anthropic-beta', 'x-app']),
  // Muse Code's client and session-correlation headers; its `x-tbh-*` headers go through MUSE_HEADER.
  muse: new Set([...COMMON_REQUEST, 'x-client-id', 'x-meta-ai-gateway-session-id', 'traceparent']),
  // The Anthropic SDK's version and features, and DeepSeek Harness's own
  // session and compaction marks (its user id is a random one of its own).
  deepseek: new Set([
    ...COMMON_REQUEST,
    'anthropic-version',
    'anthropic-beta',
    'x-deepseek-harness-user-id',
    'x-deepseek-harness-session-id',
    'x-deepseek-harness-compact',
  ]),
};
/** The SDKs' own descriptive headers (language, version, retry count): allowed for every provider. */
const SDK_HEADER = /^x-stainless-[a-z0-9-]{1,40}$/;
/** Codex's own request headers (its window, turn and beta features): its backend only. */
const CODEX_HEADER = /^x-codex-[a-z0-9-]{1,40}$/;
/** OpenCode's own request headers (its session, project, request and client): OpenCode Go only. */
const OPENCODE_HEADER = /^x-opencode-[a-z0-9-]{1,40}$/;
/** Muse Code's own request headers (its session, thread, role and invocation kind): Muse only. */
const MUSE_HEADER = /^x-tbh-[a-z0-9-]{1,40}$/;

/**
 * The query parameters passed on, for each provider, with their allowed
 * values or the pattern a value must match. All else is dropped: never `key`,
 * where Google's APIs would take a key of the agent's choosing.
 */
const QUERY: Record<GatewayProvider, Record<string, readonly string[] | RegExp>> = {
  anthropic: { beta: ['true'] },
  openai: {},
  vertex: { alt: ['sse', 'json'] },
  chatgpt: {},
  'opencode-go': { alt: ['sse', 'json'] },
  xai: {},
  openrouter: { beta: ['true'] },
  groq: {},
  // Streaming, and paging through the model list.
  gemini: { alt: ['sse'], pageSize: /^[0-9]{1,4}$/, pageToken: /^[A-Za-z0-9+/=_.-]{1,1024}$/ },
  bedrock: {},
  'bedrock-mantle': {},
  muse: {},
  // Paging through the Files API's list.
  deepseek: { after_id: /^[A-Za-z0-9_-]{1,128}$/, limit: /^[0-9]{1,4}$/ },
};

/** Response headers never passed back. */
const DROPPED_RESPONSE = new Set([
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-connection',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
  'set-cookie',
]);

function hashToken(token: string): string {
  return createHash('sha256').update(token).digest('hex');
}

class Refusal extends Error {
  constructor(
    readonly status: number,
    readonly reason: string,
    readonly retryAfterS?: number
  ) {
    super(reason);
  }
}

type AgentState = {
  route: GatewayRoute;
  tokenHash: string;
  inFlight: number;
  started: number[];
  /** A probe's token only: when it stops, and the calls it has left. */
  probe?: { expiresAt: number; callsLeft: number };
};

/** How long a probe token works, and how many calls it may make. */
export const PROBE_LIFETIME_MS = 2 * 60 * 1000;
export const PROBE_MAX_CALLS = 5;
/** Probes are kept apart from agents: an agent id never starts with this. */
const PROBE_KEY = 'probe:';
const PROBE_ID = /^[A-Za-z0-9_-]{1,64}$/;

export class ProviderGateway {
  private server: Server | null = null;
  private port = 0;
  private ready = false;
  private readonly sockets = new Set<Socket>();
  private readonly agents = new Map<string, AgentState>();
  private readonly byToken = new Map<string, string>();
  private readonly limits: GatewayLimits;
  private readonly send: UpstreamSend;
  private readonly now: () => number;
  /** When each (agent, reason) refusal was last logged: once a minute, with a count. */
  private readonly refusalsSaid = new Map<string, { at: number; count: number }>();
  private refusedTotal = 0;

  constructor(private readonly deps: GatewayDeps) {
    this.limits = { ...DEFAULT_GATEWAY_LIMITS, ...deps.limits };
    this.send = deps.send ?? proxiedUpstreamSend();
    this.now = deps.now ?? Date.now;
  }

  /** Listens on 127.0.0.1, on a port the system picks. */
  async start(): Promise<number> {
    const server = createServer((req, res) => {
      void this.handle(req, res).catch((error: unknown) => {
        // The error's kind only: its message could quote the request.
        this.deps.log.error('The provider gateway failed a request', { error: errorKind(error) });
        if (!res.headersSent) answer(res, 500, 'The provider gateway failed this request.');
        else res.destroy();
      });
    });
    server.on('upgrade', (_req, socket) => {
      socket.end('HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n');
    });
    server.on('connection', (socket) => {
      this.sockets.add(socket);
      socket.on('close', () => this.sockets.delete(socket));
    });
    await new Promise<void>((resolve, reject) => {
      server.once('error', reject);
      server.listen(0, '127.0.0.1', () => {
        server.off('error', reject);
        resolve();
      });
    });
    this.server = server;
    this.port = (server.address() as AddressInfo).port;
    return this.port;
  }

  /** The base URL an agent's CLI is given. */
  get endpoint(): string {
    if (!this.server) throw new Error('The provider gateway is not listening.');
    return `http://127.0.0.1:${this.port}`;
  }

  /** Unknown tokens are told to retry (503) until this is called. */
  setReady(): void {
    this.ready = true;
  }

  async close(): Promise<void> {
    for (const socket of this.sockets) socket.destroy();
    const server = this.server;
    this.server = null;
    if (server) await new Promise<void>((resolve) => server.close(() => resolve()));
  }

  // -- Agents ---------------------------------------------------------------

  /**
   * Fronts `route` for the agent and returns the opaque token its CLI is given.
   * A new token replaces any the agent had.
   */
  mint(agentId: string, route: GatewayRoute): string {
    if (agentId.startsWith(PROBE_KEY)) throw new Error('A probe token comes from mintProbe.');
    checkRoute(route);
    const token = `${GATEWAY_TOKEN_PREFIX}${randomBytes(32).toString('base64url')}`;
    this.forget(agentId);
    const tokenHash = hashToken(token);
    this.agents.set(agentId, { route, tokenHash, inFlight: 0, started: [] });
    this.byToken.set(tokenHash, agentId);
    return token;
  }

  /**
   * Fronts `route` for the agent with a token it already holds (read back
   * from its credentials file after a controller restart), so a running agent
   * host keeps working.
   */
  register(agentId: string, token: string, route: GatewayRoute): void {
    if (agentId.startsWith(PROBE_KEY)) throw new Error('A probe token is never registered again.');
    checkRoute(route);
    this.forget(agentId);
    const tokenHash = hashToken(token);
    this.agents.set(agentId, { route, tokenHash, inFlight: 0, started: [] });
    this.byToken.set(tokenHash, agentId);
  }

  /** The agent's login changed: later calls use `route`, with the same token. */
  update(agentId: string, route: GatewayRoute): boolean {
    checkRoute(route);
    const state = this.agents.get(agentId);
    if (!state || state.probe) return false;
    state.route = route;
    return true;
  }

  /** The login was withdrawn, or the agent left: its token stops working at once. */
  forget(agentId: string): void {
    const state = this.agents.get(agentId);
    if (!state) return;
    this.byToken.delete(state.tokenHash);
    this.agents.delete(agentId);
  }

  has(agentId: string): boolean {
    return this.agents.has(agentId);
  }

  /** For the machine report: agents fronted now, and calls refused since start. */
  counts(): { agents: number; refused: number } {
    let agents = 0;
    for (const state of this.agents.values()) if (!state.probe) agents += 1;
    return { agents, refused: this.refusedTotal };
  }

  // -- Probes ---------------------------------------------------------------

  /**
   * A token for one provider probe (the test prompt run when a login is
   * checked): it works for `PROBE_LIFETIME_MS`, for at most `PROBE_MAX_CALLS`
   * calls, on `route`'s provider routes only, and is never renewed. Call
   * `forgetProbe` when the probe ends; an expired or used-up probe also
   * stops by itself.
   */
  mintProbe(probeId: string, route: GatewayRoute): string {
    if (!PROBE_ID.test(probeId)) throw new Error('A probe id is 1 to 64 letters, digits, - or _.');
    checkRoute(route);
    this.sweepProbes();
    const key = `${PROBE_KEY}${probeId}`;
    if (this.agents.has(key)) throw new Error('This probe already has a token.');
    const token = `${GATEWAY_TOKEN_PREFIX}${randomBytes(32).toString('base64url')}`;
    const tokenHash = hashToken(token);
    this.agents.set(key, {
      route,
      tokenHash,
      inFlight: 0,
      started: [],
      probe: { expiresAt: this.now() + PROBE_LIFETIME_MS, callsLeft: PROBE_MAX_CALLS },
    });
    this.byToken.set(tokenHash, key);
    return token;
  }

  /** The probe ended: its token stops working at once. */
  forgetProbe(probeId: string): void {
    this.forget(`${PROBE_KEY}${probeId}`);
  }

  /** Probes still holding a token, expired ones dropped first. */
  probes(): number {
    this.sweepProbes();
    let probes = 0;
    for (const state of this.agents.values()) if (state.probe) probes += 1;
    return probes;
  }

  private sweepProbes(): void {
    const now = this.now();
    for (const [key, state] of [...this.agents])
      if (state.probe && now >= state.probe.expiresAt) this.forget(key);
  }

  // -- HTTP -----------------------------------------------------------------

  private authenticate(req: IncomingMessage, fromPath: string | null): string {
    const bearer = req.headers.authorization ?? '';
    const fromBearer = bearer.startsWith('Bearer ') ? bearer.slice(7).trim() : '';
    const apiKey = header(req.headers, 'x-api-key') ?? header(req.headers, 'x-goog-api-key') ?? '';
    const token = fromPath ?? (fromBearer.startsWith(GATEWAY_TOKEN_PREFIX) ? fromBearer : apiKey);
    const agentId = token.startsWith(GATEWAY_TOKEN_PREFIX)
      ? this.byToken.get(hashToken(token))
      : undefined;
    if (agentId) {
      const probe = this.agents.get(agentId)?.probe;
      if (probe && this.now() >= probe.expiresAt) {
        this.forget(agentId);
        throw new Refusal(401, 'probe_expired');
      }
      return agentId;
    }
    if (!this.ready) throw new Refusal(503, 'starting', 1);
    throw new Refusal(401, 'unknown_token');
  }

  /** The route called, the upstream path it goes to, and the path's match. */
  private route(
    state: AgentState,
    method: string,
    path: string
  ): { allowed: AllowedRoute; upstreamPath: string; match: RegExpExecArray } {
    for (const allowed of ROUTES[state.route.provider]) {
      if (allowed.method !== method) continue;
      const match = allowed.path.exec(path);
      if (!match) continue;
      if (allowed.projectInPath) {
        const bound = state.route.vertex;
        if (!bound || match[1] !== bound.project || match[2] !== bound.region)
          throw new Refusal(403, 'vertex_project');
      }
      const upstreamPath = allowed.to ? allowed.to(match, state.route) : path;
      if (upstreamPath === null) throw new Refusal(403, 'route');
      return { allowed, upstreamPath, match };
    }
    throw new Refusal(403, 'route');
  }

  private admit(state: AgentState): void {
    const now = this.now();
    state.started = state.started.filter((at) => now - at < 60_000);
    if (state.inFlight >= this.limits.maxConcurrentPerAgent)
      throw new Refusal(429, 'concurrency', 1);
    if (state.started.length >= this.limits.maxPerMinutePerAgent) {
      const wait = Math.ceil((60_000 - (now - state.started[0]!)) / 1000);
      throw new Refusal(429, 'rate', Math.max(1, wait));
    }
    if (state.probe && state.probe.callsLeft <= 0) throw new Refusal(401, 'probe_used');
    if (state.probe) state.probe.callsLeft -= 1;
    state.started.push(now);
    state.inFlight += 1;
  }

  private async handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    const started = this.now();
    const raw = req.url ?? '';
    const method = req.method ?? 'GET';
    let agentId: string | null = null;
    let provider: GatewayProvider | null = null;
    let routeName = 'unmatched';
    let admitted: AgentState | null = null;
    try {
      if (!raw.startsWith('/') || raw.startsWith('//')) throw new Refusal(400, 'not_origin_form');
      const url = new URL(raw, 'http://gateway.invalid');
      const rawPath = raw.split('?')[0]!;
      if (/%5c/i.test(rawPath)) throw new Refusal(403, 'route');
      const encodedSlash = /%2f/i.test(rawPath);
      // A CLI that sends no credential of its own (Claude Code on Vertex with
      // its own auth skipped) is given a base URL carrying its token instead.
      const inPath = TOKEN_IN_PATH.exec(url.pathname);
      const path = inPath ? inPath[2]! : url.pathname;
      agentId = this.authenticate(req, inPath ? inPath[1]! : null);
      const state = this.agents.get(agentId)!;
      provider = state.route.provider;
      const { allowed, upstreamPath, match } = this.route(state, method, path);
      routeName = allowed.name;
      if (encodedSlash && !allowed.profileArnInPath) throw new Refusal(403, 'route');
      const keepAlive = allowed.keepsAlive?.(match, url.searchParams) === true;
      const length = header(req.headers, 'content-length');
      if (length !== null && Number(length) > this.limits.maxBodyBytes)
        throw new Refusal(413, 'body_too_large');
      this.admit(state);
      admitted = state;
      const route = state.route;
      const credentialFor = async (ask: () => Promise<unknown>) => {
        try {
          await ask();
          return await route.credential();
        } catch (error) {
          const refused = loginRefused(error);
          // A fixed reason, never the error: a failed exchange could quote a credential.
          this.deps.log.warn('The provider gateway could not get an agent’s credential', {
            agentId,
            provider,
            reason: refused ? 'credential_refused' : 'credential_unavailable',
          });
          // A login its provider refused is said as a sign-in refused, so the
          // agent's failed turn has its login checked again.
          throw refused ? new Refusal(401, 'credential_refused') : new Refusal(502, 'credential');
        }
      };
      const target = (credential: GatewayCredential) => ({
        url: new URL(
          `${route.upstream}${upstreamPath}${keptQuery(route.provider, url.searchParams)}`
        ),
        method,
        headers: {
          ...withBetas(
            requestHeaders(route.provider, req.headers, keyAsRouteSends(allowed, credential)),
            route.anthropicBetas ?? []
          ),
          ...(keepAlive ? { 'accept-encoding': 'identity' } : {}),
        },
      });
      const credential = await credentialFor(async () => {});
      const rewrite =
        route.bedrock?.dropMismatchedThinking &&
        allowed.name === 'bedrock_runtime' &&
        (match[2] === 'invoke' || match[2] === 'invoke-with-response-stream')
          ? withMismatchedThinkingDropped
          : null;
      let status: number;
      if (!route.rejected && !rewrite) {
        status = await this.forward(req, res, target(credential), keepAlive ? started : null);
      } else {
        if (keepAlive) throw new Error('A kept-alive route never has its body held.');
        // The body is held: to be changed, or, for a renewable credential,
        // so that a refused call can be sent again.
        const held = await readBody(req, this.limits.maxBodyBytes);
        const body = rewrite ? rewrite(held) : held;
        let response = await this.send1(res, target(credential), body);
        if (response.statusCode === 401 && route.rejected) {
          response.resume();
          const renewed = await credentialFor(() => route.rejected!(credential.value));
          response = await this.send1(res, target(renewed), body);
        }
        status = await this.relay(res, response);
      }
      this.deps.log.debug('Provider call', {
        agentId,
        provider,
        route: routeName,
        status,
        ms: this.now() - started,
      });
    } catch (error) {
      if (!(error instanceof Refusal)) throw error;
      this.refused(agentId, provider, routeName, error);
      if (!res.headersSent) answer(res, error.status, describe(error), error.retryAfterS);
      // A kept-alive answer already said why, as its stream's last event.
      else if (!res.writableEnded) res.destroy();
    } finally {
      if (admitted) admitted.inFlight -= 1;
    }
  }

  /**
   * Streams the call upstream and the answer back, kept alive while the
   * provider is slow to start it where the route says, counting from when
   * the call came (`keptAliveFrom`, `relayKeptAlive`); resolves with the
   * provider's status.
   */
  private async forward(
    req: IncomingMessage,
    res: ServerResponse,
    target: { url: URL; method: string; headers: OutgoingHttpHeaders },
    keptAliveFrom: number | null
  ): Promise<number> {
    let upstream: Awaited<ReturnType<UpstreamSend>>;
    try {
      upstream = await this.send(target.url, {
        method: target.method,
        headers: target.headers,
        timeoutMs: this.limits.idleTimeoutMs,
      });
    } catch {
      throw new Refusal(502, 'upstream_unreachable');
    }
    const abandon = () => {
      if (!res.writableFinished) upstream.request.destroy(new Error('the agent went away'));
    };
    res.once('close', abandon);
    const body = pipeline(req, limitBytes(this.limits.maxBodyBytes), upstream.request).catch(
      (error: unknown) => {
        upstream.request.destroy(error instanceof Error ? error : new Error(String(error)));
        return error;
      }
    );
    const failed = async () =>
      (await body) instanceof BodyTooLarge
        ? new Refusal(413, 'body_too_large')
        : new Refusal(502, 'upstream_failed');
    if (keptAliveFrom !== null)
      return this.relayKeptAlive(res, upstream.response, failed, keptAliveFrom);
    let response: IncomingMessage;
    try {
      response = await upstream.response;
    } catch {
      throw await failed();
    }
    return this.relay(res, response);
  }

  /**
   * The provider's streamed answer, kept alive while it is slow to start: one
   * that hasn't come within `sseKeepaliveAfterMs` is answered `200` as an
   * event stream there and then, with a comment every `sseKeepaliveEveryMs`,
   * and the provider's answer follows once it comes: its events as they are,
   * or, for an error or no answer at all, one last event carrying the error
   * as the Gemini API words one (`{"error": {...}}`), as does a success that
   * isn't a plain event stream, which agy could not read after the comments.
   * An answer that comes in time is passed back as it is, its status included.
   * The wait counts from when the call came (`since`), so the time spent
   * getting the credential and reaching the provider is not added to it.
   */
  private async relayKeptAlive(
    res: ServerResponse,
    pending: Promise<IncomingMessage>,
    failed: () => Promise<Refusal>,
    since: number
  ): Promise<number> {
    let beat: NodeJS.Timeout | undefined;
    const early = setTimeout(
      () => {
        if (res.headersSent || res.destroyed) return;
        res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' });
        res.write(SSE_KEEPALIVE);
        beat = setInterval(() => res.write(SSE_KEEPALIVE), this.limits.sseKeepaliveEveryMs);
      },
      Math.max(0, this.limits.sseKeepaliveAfterMs - (this.now() - since))
    );
    const stop = () => {
      clearTimeout(early);
      clearInterval(beat);
    };
    res.once('close', stop);
    let response: IncomingMessage;
    try {
      response = await pending;
    } catch {
      const refusal = await failed();
      if (res.headersSent && !res.destroyed)
        res.end(sseError({ code: refusal.status, message: describe(refusal) }));
      throw refusal;
    } finally {
      stop();
      res.off('close', stop);
    }
    if (!res.headersSent) return this.relay(res, response);
    const status = response.statusCode ?? 502;
    const encoding = header(response.headers, 'content-encoding');
    const plain = encoding === null || encoding === 'identity';
    const events = /^text\/event-stream\b/i.test(header(response.headers, 'content-type') ?? '');
    const ok = status >= 200 && status < 300;
    if (ok && plain && events) {
      try {
        await pipeline(response, res);
      } catch (error) {
        this.deps.log.debug('A provider answer ended early', { error: errorKind(error) });
      }
      return status;
    }
    const said = await readCapped(response, MAX_ERROR_BYTES);
    if (ok) {
      // A success the gateway won't pass on is its own refusal, counted and said as one.
      const refusal = new Refusal(502, plain ? 'upstream_not_event_stream' : 'upstream_encoding');
      res.end(sseError({ code: refusal.status, message: describe(refusal) }));
      throw refusal;
    }
    res.end(
      sseError(providerError(said) ?? { code: status, message: `The provider answered ${status}.` })
    );
    return status;
  }

  /** Sends a held body upstream once; resolves with the provider's answer, not yet passed back. */
  private async send1(
    res: ServerResponse,
    target: { url: URL; method: string; headers: OutgoingHttpHeaders },
    body: Buffer
  ): Promise<IncomingMessage> {
    let upstream: Awaited<ReturnType<UpstreamSend>>;
    try {
      upstream = await this.send(target.url, {
        method: target.method,
        headers: { ...target.headers, 'content-length': body.length },
        timeoutMs: this.limits.idleTimeoutMs,
      });
    } catch {
      throw new Refusal(502, 'upstream_unreachable');
    }
    const abandon = () => upstream.request.destroy(new Error('the agent went away'));
    res.once('close', abandon);
    upstream.request.end(body);
    try {
      return await upstream.response;
    } catch {
      throw new Refusal(502, 'upstream_failed');
    } finally {
      res.off('close', abandon);
    }
  }

  /** Streams the provider's answer back; resolves with the status sent. */
  private async relay(res: ServerResponse, response: IncomingMessage): Promise<number> {
    res.writeHead(response.statusCode ?? 502, responseHeaders(response.headers));
    try {
      await pipeline(response, res);
    } catch (error) {
      this.deps.log.debug('A provider answer ended early', { error: errorKind(error) });
    }
    return response.statusCode ?? 502;
  }

  private refused(
    agentId: string | null,
    provider: GatewayProvider | null,
    route: string,
    refusal: Refusal
  ): void {
    this.refusedTotal += 1;
    const key = `${agentId ?? '-'}:${refusal.reason}`;
    const now = this.now();
    const said = this.refusalsSaid.get(key);
    if (said && now - said.at < 60_000) {
      said.count += 1;
      return;
    }
    this.refusalsSaid.set(key, { at: now, count: 0 });
    this.deps.log.warn('The provider gateway refused a call', {
      agentId,
      provider,
      route,
      status: refusal.status,
      reason: refusal.reason,
      sinceLastSaid: said?.count ?? 0,
    });
  }
}

class BodyTooLarge extends Error {}

/** What keeps an event stream alive: a comment, which a client reads past. */
const SSE_KEEPALIVE = ': keepalive\n\n';
/** The most of a provider's error answer read to pass on in a kept-alive stream. */
const MAX_ERROR_BYTES = 64 * 1024;

/** One event carrying `error` as the Gemini API words an error, ending a kept-alive stream. */
function sseError(error: object): string {
  return `data: ${JSON.stringify({ error })}\n\n`;
}

/**
 * The error a Gemini API or Vertex AI error answer carries (`{"error": {...}}`,
 * or the same as a stream's one item), or null for anything else, a body cut
 * short included.
 */
function providerError(body: Buffer | null): object | null {
  if (body === null) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(body.toString('utf8'));
  } catch {
    return null;
  }
  const item: unknown = Array.isArray(parsed) ? parsed[0] : parsed;
  const error = (item as { error?: unknown } | null)?.error;
  return error !== null && typeof error === 'object' && !Array.isArray(error) ? error : null;
}

/** The whole of `stream`, or null once it is past `max` bytes (the rest is left unread). */
async function readCapped(stream: IncomingMessage, max: number): Promise<Buffer | null> {
  const chunks: Buffer[] = [];
  let seen = 0;
  try {
    for await (const chunk of stream) {
      seen += (chunk as Buffer).length;
      if (seen > max) {
        stream.destroy();
        return null;
      }
      chunks.push(chunk as Buffer);
    }
  } catch {
    return null;
  }
  return Buffer.concat(chunks);
}

/** The whole request body, refused (413) past `max` bytes. */
/** The beta Bedrock takes `thinking.block_binding` under. */
const THINKING_BINDING_BETA = 'thinking-binding-controls-2026-08-01';

/**
 * An InvokeModel body with adaptive thinking, asking Bedrock to drop an
 * earlier thinking block bound to another conversation rather than refuse
 * the whole call. Claude 5.5 models bind each thinking block to the request
 * it was made in, tool list included: when a CLI's tools change within a
 * conversation (Junie re-picks them after a steer), every later call in it is
 * refused ("Invalid `signature` in `thinking` block … The `tools` list
 * differs"), and the conversation can't go on. Checked on Bedrock in
 * eu-west-1 (Opus, Sonnet and Haiku 5.5; Sonnet 5 takes it too): the beta goes
 * in the body's `anthropic_beta`, as InvokeModel takes it, not as a header.
 * Any other body, one that isn't JSON included, goes as it came.
 */
function withMismatchedThinkingDropped(body: Buffer): Buffer {
  let parsed: unknown;
  try {
    parsed = JSON.parse(body.toString('utf8'));
  } catch {
    return body;
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return body;
  const request = parsed as Record<string, unknown>;
  const thinking = request.thinking as Record<string, unknown> | undefined;
  if (!thinking || typeof thinking !== 'object' || thinking.type !== 'adaptive') return body;
  const betas = Array.isArray(request.anthropic_beta) ? request.anthropic_beta : [];
  return Buffer.from(
    JSON.stringify({
      ...request,
      anthropic_beta: betas.includes(THINKING_BINDING_BETA)
        ? betas
        : [...betas, THINKING_BINDING_BETA],
      thinking: {
        ...thinking,
        block_binding: {
          prefix_mismatch_behavior: 'drop_block',
          ...(thinking.block_binding as Record<string, unknown> | undefined),
        },
      },
    })
  );
}

async function readBody(req: IncomingMessage, max: number): Promise<Buffer> {
  const chunks: Buffer[] = [];
  let seen = 0;
  for await (const chunk of req) {
    seen += (chunk as Buffer).length;
    if (seen > max) throw new Refusal(413, 'body_too_large');
    chunks.push(chunk as Buffer);
  }
  return Buffer.concat(chunks);
}

function limitBytes(max: number): Transform {
  let seen = 0;
  return new Transform({
    transform(chunk: Buffer, _encoding: BufferEncoding, done: TransformCallback) {
      seen += chunk.length;
      if (seen > max) done(new BodyTooLarge(`The request body is larger than ${max} bytes.`));
      else done(null, chunk);
    },
  });
}

function requestHeaders(
  provider: GatewayProvider,
  incoming: IncomingHttpHeaders,
  credential: GatewayCredential
): OutgoingHttpHeaders {
  const allowed = REQUEST_HEADERS[provider];
  const headers: OutgoingHttpHeaders = {};
  for (const [name, value] of Object.entries(incoming)) {
    if (value === undefined) continue;
    if (
      !(
        allowed.has(name) ||
        SDK_HEADER.test(name) ||
        (provider === 'chatgpt' && CODEX_HEADER.test(name)) ||
        (provider === 'opencode-go' && OPENCODE_HEADER.test(name)) ||
        (provider === 'muse' && MUSE_HEADER.test(name))
      )
    )
      continue;
    headers[name] = value;
  }
  for (const [name, value] of Object.entries(credential.extra ?? {}))
    headers[name.toLowerCase()] = value;
  headers[credential.header.toLowerCase()] = credential.value;
  return headers;
}

/** `headers` with each of `betas` in `anthropic-beta`, after the flags already there. */
function withBetas(headers: OutgoingHttpHeaders, betas: readonly string[]): OutgoingHttpHeaders {
  if (betas.length === 0) return headers;
  const sent = headers['anthropic-beta'];
  const flags = (Array.isArray(sent) ? sent.join(',') : String(sent ?? ''))
    .split(',')
    .map((flag) => flag.trim())
    .filter(Boolean);
  return {
    ...headers,
    'anthropic-beta': [...new Set([...flags, ...betas])].join(','),
  };
}

/** The credential as `allowed` sends it: its key in the route's own header, where it has one. */
function keyAsRouteSends(allowed: AllowedRoute, credential: GatewayCredential): GatewayCredential {
  if (!allowed.keyIn) return credential;
  return {
    header: allowed.keyIn,
    value: allowed.keyIn === 'authorization' ? `Bearer ${credential.value}` : credential.value,
  };
}

/** The query string passed on: only the provider's own parameters, with allowed values. */
function keptQuery(provider: GatewayProvider, params: URLSearchParams): string {
  const allowed = QUERY[provider];
  const kept = new URLSearchParams();
  for (const [name, value] of params) {
    if (!Object.hasOwn(allowed, name)) continue;
    const values = allowed[name]!;
    if (values instanceof RegExp ? values.test(value) : values.includes(value))
      kept.append(name, value);
  }
  const text = kept.toString();
  return text ? `?${text}` : '';
}

/** What kind of error it was, for a log line: its code or class, never its message. */
function errorKind(error: unknown): string {
  const code = (error as { code?: unknown } | null)?.code;
  if (typeof code === 'string' && /^[A-Z0-9_]{1,40}$/.test(code)) return code;
  return error instanceof Error ? error.constructor.name : 'unknown';
}

function responseHeaders(incoming: IncomingHttpHeaders): OutgoingHttpHeaders {
  const headers: OutgoingHttpHeaders = {};
  for (const [name, value] of Object.entries(incoming)) {
    if (value === undefined || DROPPED_RESPONSE.has(name)) continue;
    headers[name] = value;
  }
  return headers;
}

function header(headers: IncomingHttpHeaders, name: string): string | null {
  const value = headers[name];
  const text = Array.isArray(value) ? value[0] : value;
  return text ? text : null;
}

/** Whether the provider itself refused the login (the sign-in must be given again), not just failed to answer. */
function loginRefused(error: unknown): boolean {
  if (error instanceof ChatgptRefreshRefused) return true;
  return (
    error instanceof TokenRefused &&
    error.status >= 400 &&
    error.status < 500 &&
    error.status !== 429
  );
}

function describe(refusal: Refusal): string {
  switch (refusal.reason) {
    case 'starting':
      return 'The agents controller is starting; retry in a moment.';
    case 'unknown_token':
      return 'This token is not one the agents controller issued, or its login was withdrawn.';
    case 'probe_expired':
    case 'probe_used':
      return 'This probe token has expired or been used up.';
    case 'route':
    case 'vertex_project':
      return 'The provider gateway does not forward this call.';
    case 'body_too_large':
      return 'The request is larger than the provider gateway allows.';
    case 'concurrency':
    case 'rate':
      return 'Too many calls from this agent at once; retry shortly.';
    case 'credential':
      return 'The agents controller could not get this agent’s provider login.';
    case 'credential_refused':
      return 'The provider no longer accepts this agent’s login (credential refused, 401); give it again.';
    case 'upstream_unreachable':
    case 'upstream_failed':
      return 'The agents controller could not reach the provider.';
    case 'upstream_not_event_stream':
      return 'The provider answered with something other than an event stream, which the gateway does not pass on here.';
    case 'upstream_encoding':
      return 'The provider answered in an encoding the gateway does not pass on.';
    default:
      return 'The provider gateway refused this call.';
  }
}

function answer(res: ServerResponse, status: number, detail: string, retryAfterS?: number): void {
  const text = JSON.stringify({ type: 'error', error: { type: 'gateway_error', message: detail } });
  res.writeHead(status, {
    'Content-Type': 'application/json',
    'Content-Length': Buffer.byteLength(text),
    ...(retryAfterS === undefined ? {} : { 'Retry-After': String(retryAfterS) }),
  });
  res.end(text);
}
