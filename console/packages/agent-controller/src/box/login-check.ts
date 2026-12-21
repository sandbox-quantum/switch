import {
  defaultModel,
  type GoogleCredentials,
  qwenMantleModel,
  type ModelKeyLogin,
  parseBedrockLogin,
  parseModelKeyLogin,
  parseVertexLogin,
} from '@switch-console/agent-providers';
import type { GivenLogin } from '../sealed-logins';
import { isVertexRegion } from './cloud-regions';
import { type UpstreamSend, upstreamFor } from './provider-gateway';
import { proxiedUpstreamSend } from './proxy-transport';
import { TokenRefused, TokenUnreachable, VertexTokens } from './vertex-tokens';

/**
 * Whether a login given to the machine works with its provider, beyond the
 * CLI's own sign-in check.
 *
 * A Vertex AI login and a Codex API key need it. Claude Code runs with
 * `CLAUDE_CODE_SKIP_VERTEX_AUTH=1` here, because the box buys Google's access
 * tokens itself (`vertex-tokens.ts`), so Claude's check passes without ever
 * asking Google, and a made-up key file would read "ok" until the first real
 * message. So the box asks Google for one access token, as an agent's first
 * call would, before it says the login is ok.
 *
 * Codex's status check only says a key is there, never whether OpenAI takes
 * it. So the box lists OpenAI's models with it (`GET /v1/models`, which costs
 * nothing), through its own proxy as the provider gateway's calls go. A
 * restricted key whose Models permission is None is refused that (403,
 * "Missing scopes: api.model.read") though Codex, which calls only
 * Responses, runs on it: so a 403 there is asked again of Responses with an
 * empty request (`POST /v1/responses` with `{}`), which costs nothing either.
 * OpenAI checks the key and its permissions before the request, so a key
 * Responses takes is answered 400 for the missing model, and one it doesn't
 * 401 or 403. An
 * OpenCode Go key is asked for its usage the same way (`GET
 * /inference/go/v1/usage` on opencode.ai), which also says whether its
 * account has the OpenCode Go subscription. Antigravity's Gemini API key
 * lists the Gemini API's models, as a Gemini API model key does.
 *
 * - `ok`: Google gave a token, or the login isn't a Vertex one.
 * - `rejected`: Google refused the key, or it can't be used to ask at all.
 * - `unsubscribed`: the key is good, but its account lacks the subscription
 *   the login needs (OpenCode Go answers 403).
 * - `no_model`: Amazon Bedrock (or its Mantle API) has no such model in the
 *   login's region (404), so the key could not be tried on it; refused like
 *   `rejected`, but saying the model is the trouble.
 * - `unreachable`: no answer from Google (or a passing error on its side), so
 *   nothing is known about the key: never reported as ok.
 *
 * A model provider's key (`model-key`), and Claude Code's Bedrock API key,
 * are tried once with their model provider the same way: xAI, Groq, OpenAI,
 * Anthropic and the Gemini API list their models; OpenRouter, whose model
 * list is public, describes the key (`GET /api/v1/key`); Amazon Bedrock runs a
 * one-token Converse on the model the agent will run on, the login's or with
 * none the region's default (its model list is on a control host the box
 * can't reach), Bedrock's Mantle API one-token Messages; a
 * Vertex AI key gets a token from Google, as Claude's Vertex AI login does.
 * A key the model provider refuses is `rejected`; anything it says that isn't
 * about the key is `unreachable`, and the login is kept unconfirmed.
 *
 * Only the verdict comes back: nothing Google said, and nothing of the key.
 * (#2717 refines this: a refusal carries the model provider's own reason, and
 * a key refused when first given, never having worked, is dropped while one
 * that worked before is kept. Its rule applies where `modelKeyVerdict` and
 * `keyVerdict` say `rejected`; the reason each answer gave is already read,
 * as `KeyAnswer.reason`.)
 */
export type LoginVerdict = 'ok' | 'rejected' | 'unsubscribed' | 'no_model' | 'unreachable';

export type LoginCheck = (login: GivenLogin) => Promise<LoginVerdict>;

/** Google's answers that say nothing about the key: try again later. */
function passing(status: number): boolean {
  return status === 408 || status === 429 || status >= 500;
}

export function verdictFor(error: unknown): LoginVerdict {
  if (error instanceof TokenUnreachable) return 'unreachable';
  if (error instanceof TokenRefused) return passing(error.status) ? 'unreachable' : 'rejected';
  // Anything else happened before Google was asked (the key couldn't sign the
  // request, or names another token endpoint): the key is no good.
  return 'rejected';
}

/**
 * The check for given logins. `tokens` makes a fresh `VertexTokens` for each
 * check, so a token cached for running agents never stands in for asking
 * Google again; replaced in tests.
 */
export function givenLoginCheck(
  tokens: (credentials: GoogleCredentials) => Pick<VertexTokens, 'token'> = (credentials) =>
    new VertexTokens(credentials),
  openAiModels: KeyStatus = proxiedOpenAiModels(),
  openCodeGoUsage: KeyStatus = proxiedOpenCodeGoUsage(),
  ask: AskProvider = proxiedAsk(),
  openAiResponses: KeyStatus = proxiedOpenAiResponses()
): LoginCheck {
  const vertexToken = async (credentials: () => GoogleCredentials): Promise<LoginVerdict> => {
    let source: Pick<VertexTokens, 'token'>;
    try {
      source = tokens(credentials());
    } catch {
      return 'rejected';
    }
    try {
      await source.token();
      return 'ok';
    } catch (error) {
      return verdictFor(error);
    }
  };
  return async (login) => {
    if (login.provider === 'codex' && login.kind === 'api-key')
      return codexKeyVerdict(login.credential, openAiModels, openAiResponses);
    // An OpenCode Go key, OpenCode's or Pi's.
    if ((login.provider === 'opencode' || login.provider === 'pi') && login.kind === 'api-key')
      return keyVerdict(login.credential, openCodeGoUsage, 'unsubscribed');
    if (login.provider === 'muse' && login.kind === 'api-key')
      return museKeyVerdict(login.credential, ask);
    // Antigravity's Gemini API key, listed with as a Gemini API model key is.
    if (login.provider === 'antigravity' && login.kind === 'api-key') {
      const key: ModelKeyLogin = { v: 1, provider: 'google', key: login.credential };
      return modelKeyVerdict('google', modelKeyAsk(login.provider, key), ask);
    }
    if (login.kind === 'model-key' || (login.provider === 'claude' && login.kind === 'bedrock')) {
      let key: ModelKeyLogin;
      try {
        key = checkedKey(login);
      } catch {
        return 'rejected';
      }
      if (key.provider === 'vertex') {
        // A region the gateway has no host for: no agent call could be made with it.
        if (!isVertexRegion(key.region ?? '')) return 'rejected';
        const { serviceAccount } = key;
        return vertexToken(() => serviceAccount as GoogleCredentials);
      }
      let request: KeyAsk;
      try {
        request = modelKeyAsk(login.provider, key);
      } catch {
        // Nothing to ask it with (a Bedrock region the gateway has no host for): no good.
        return 'rejected';
      }
      return modelKeyVerdict(key.provider, request, ask);
    }
    // Claude Code's and Antigravity's own Vertex AI login: Google mints it a token.
    if (login.kind !== 'vertex') return 'ok';
    return vertexToken(() => parseVertexLogin(login.credential).credentials);
  };
}

/** The request that tries Muse Code's Meta API key (`META_API_KEY`) against Meta's model catalog. */
export function museKeyAsk(key: string): KeyAsk {
  return {
    url: `${upstreamFor('muse')}/muse-code/models`,
    method: 'GET',
    headers: { authorization: `Bearer ${key}`, accept: 'application/json' },
  };
}

/** Verdict on Muse Code's Meta API key from Meta's model catalog answer: 401/403 is rejected, anything else non-2xx is unreachable. */
export async function museKeyVerdict(key: string, ask: AskProvider): Promise<LoginVerdict> {
  let answer: KeyAnswer;
  try {
    answer = await ask(museKeyAsk(key));
  } catch {
    return 'unreachable';
  }
  if (answer.status >= 200 && answer.status < 300) return 'ok';
  if (answer.status === 401 || answer.status === 403) return 'rejected';
  return 'unreachable';
}

/** The model provider login a check tries: a `model-key` login's, or Claude Code's Bedrock key as one. */
function checkedKey(login: Pick<GivenLogin, 'kind' | 'credential'>): ModelKeyLogin {
  if (login.kind === 'model-key') return parseModelKeyLogin(login.credential);
  const bedrock = parseBedrockLogin(login.credential);
  return {
    v: 1,
    provider: 'amazon-bedrock',
    key: bedrock.key,
    region: bedrock.region,
    ...(bedrock.model ? { model: bedrock.model } : {}),
  };
}

/** One request that tries a key with its model provider. */
export type KeyAsk = {
  url: string;
  method: 'GET' | 'POST';
  headers: Record<string, string>;
  body?: string;
};

/**
 * What a model provider answered a `KeyAsk`: the status, and the reason in
 * its own fixed words where it gave one (an error code or type, such as
 * Gemini's `API_KEY_INVALID`): never its message, which can echo the key.
 */
export type KeyAnswer = { status: number; reason: string | null };

/** Sends a `KeyAsk` and resolves with the answer; throws when none came. Replaced in tests. */
export type AskProvider = (ask: KeyAsk) => Promise<KeyAnswer>;

/** The smallest Bedrock Converse or Mantle Messages call: one token out. */
const ONE_TOKEN_PROMPT = 'Reply with OK.';

/**
 * The request that tries `key` for a CLI provider's login. Each goes to the
 * host the gateway would send the agents' calls to: the region's for Bedrock
 * and Mantle, which Qwen Code uses. A Bedrock key that names no model is
 * tried on the one its agents run on instead (`defaultModel`).
 */
export function modelKeyAsk(provider: string, key: ModelKeyLogin): KeyAsk {
  const json = { 'content-type': 'application/json', accept: 'application/json' };
  switch (key.provider) {
    case 'anthropic':
      return {
        url: `${upstreamFor('anthropic')}/v1/models`,
        method: 'GET',
        headers: {
          'x-api-key': key.key,
          'anthropic-version': '2023-06-01',
          accept: 'application/json',
        },
      };
    case 'openai':
    case 'xai':
      return {
        url: `${upstreamFor(key.provider)}/v1/models`,
        method: 'GET',
        headers: { authorization: `Bearer ${key.key}`, accept: 'application/json' },
      };
    case 'groq':
      return {
        url: `${upstreamFor('groq')}/openai/v1/models`,
        method: 'GET',
        headers: { authorization: `Bearer ${key.key}`, accept: 'application/json' },
      };
    case 'openrouter':
      return {
        url: `${upstreamFor('openrouter')}/api/v1/key`,
        method: 'GET',
        headers: { authorization: `Bearer ${key.key}`, accept: 'application/json' },
      };
    case 'google':
      return {
        url: `${upstreamFor('gemini')}/v1beta/models`,
        method: 'GET',
        headers: { 'x-goog-api-key': key.key, accept: 'application/json' },
      };
    case 'amazon-bedrock': {
      const region = key.region ?? '';
      const model = key.model ?? defaultModel('amazon-bedrock', region);
      if (provider === 'qwen')
        return {
          url: `${upstreamFor('bedrock-mantle', { region })}/anthropic/v1/messages`,
          method: 'POST',
          headers: {
            ...json,
            authorization: `Bearer ${key.key}`,
            'anthropic-version': '2023-06-01',
          },
          body: JSON.stringify({
            model: qwenMantleModel(key.model),
            max_tokens: 1,
            messages: [{ role: 'user', content: ONE_TOKEN_PROMPT }],
          }),
        };
      return {
        url: `${upstreamFor('bedrock', { region })}/model/${encodeURIComponent(model)}/converse`,
        method: 'POST',
        headers: { ...json, authorization: `Bearer ${key.key}` },
        body: JSON.stringify({
          messages: [{ role: 'user', content: [{ text: ONE_TOKEN_PROMPT }] }],
          inferenceConfig: { maxTokens: 1 },
        }),
      };
    }
    case 'vertex':
      throw new Error('A Vertex AI login is tried by getting a token from Google.');
  }
}

/**
 * The verdict on a model provider's key from what it answered `ask`: refused
 * (401, 403; Gemini's 400 naming the key invalid; xAI's 400 `invalid-argument`; Bedrock's or Mantle's 400
 * or 404, which say the login's model can't be called with it), or nothing
 * known about the key (a passing fault, a slow-down, no answer, anything
 * else).
 */
export async function modelKeyVerdict(
  modelProvider: ModelKeyLogin['provider'],
  request: KeyAsk,
  ask: AskProvider
): Promise<LoginVerdict> {
  let answer: KeyAnswer;
  try {
    answer = await ask(request);
  } catch {
    // Never the error: it could carry what was sent.
    return 'unreachable';
  }
  const { status, reason } = answer;
  if (status >= 200 && status < 300) return 'ok';
  if (status === 401 || status === 403) return 'rejected';
  if (passing(status)) return 'unreachable';
  // Bedrock's or Mantle's 404: the login's model isn't served in its region, whatever the key.
  if (modelProvider === 'amazon-bedrock' && status === 404) return 'no_model';
  if (modelProvider === 'amazon-bedrock' && status === 400) return 'rejected';
  if (modelProvider === 'google' && status === 400 && reason === 'API_KEY_INVALID')
    return 'rejected';
  // xAI answers a key it doesn't take with 400 `invalid-argument` ("Incorrect API key provided"):
  // the model list it was asked for takes no other argument.
  if (modelProvider === 'xai' && status === 400 && reason === 'invalid-argument') return 'rejected';
  return 'unreachable';
}

/** Words a model provider's error answer names its reason with, never longer than a code. */
const REASON = /^[A-Za-z][A-Za-z0-9_.:#-]{0,63}$/;

/**
 * The reason in a model provider's error answer, in its own fixed words: an
 * error `reason` in Google's details, an AWS error type, or an error's code
 * or type. Never a message.
 */
export function answerReason(body: string, errorType: string | undefined): string | null {
  const word = (value: unknown) =>
    typeof value === 'string' && REASON.test(value) ? value.replace(/^.*#/, '') : null;
  if (word(errorType?.split(':')[0])) return word(errorType?.split(':')[0]);
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== 'object') return null;
  const value = parsed as Record<string, unknown>;
  const error = (value.error && typeof value.error === 'object' ? value.error : {}) as Record<
    string,
    unknown
  >;
  const details = Array.isArray(error.details) ? (error.details as unknown[]) : [];
  for (const detail of details) {
    const reason = word((detail as Record<string, unknown> | null)?.reason);
    if (reason) return reason;
  }
  return (
    word(error.type) ??
    word(error.code) ??
    word(error.status) ??
    word(value.__type) ??
    word(value.type) ??
    word(value.code)
  );
}

/** The most of an answer's body read for its reason. */
const ANSWER_READ_BYTES = 16 * 1024;

/** `AskProvider` through the box's proxy, as the provider gateway's calls go. */
export function proxiedAsk(
  send = proxiedUpstreamSend(),
  timeoutMs = KEY_CHECK_TIMEOUT_MS
): AskProvider {
  return async ({ url, method, headers, body }) => {
    const { request, response } = await send(new URL(url), {
      method,
      headers:
        body === undefined ? headers : { ...headers, 'content-length': Buffer.byteLength(body) },
      timeoutMs,
    });
    if (body === undefined) request.end();
    else request.end(body);
    const answer = await response;
    const status = answer.statusCode ?? 0;
    if (status >= 200 && status < 300) {
      answer.resume();
      return { status, reason: null };
    }
    let read = '';
    for await (const chunk of answer) {
      if (read.length < ANSWER_READ_BYTES) read += String(chunk);
    }
    const errorType = answer.headers['x-amzn-errortype'];
    return {
      status,
      reason: answerReason(
        read.slice(0, ANSWER_READ_BYTES),
        typeof errorType === 'string' ? errorType : undefined
      ),
    };
  };
}

/**
 * Asks the provider something with `key` (OpenAI's models, OpenCode Go's
 * usage); resolves with the HTTP status it answered, and throws when no
 * answer came. Replaced in tests.
 */
export type KeyStatus = (key: string) => Promise<number>;

const KEY_CHECK_TIMEOUT_MS = 15_000;

/** `KeyStatus` for OpenAI's models. */
export function proxiedOpenAiModels(
  send = proxiedUpstreamSend(),
  timeoutMs = KEY_CHECK_TIMEOUT_MS
): KeyStatus {
  return proxiedKeyStatus(`${upstreamFor('openai')}/v1/models`, send, timeoutMs);
}

/** `KeyStatus` for an empty Responses request: 400 from a key Responses takes, as it names no model. */
export function proxiedOpenAiResponses(
  send = proxiedUpstreamSend(),
  timeoutMs = KEY_CHECK_TIMEOUT_MS
): KeyStatus {
  return proxiedKeyStatus(`${upstreamFor('openai')}/v1/responses`, send, timeoutMs, '{}');
}

/** `KeyStatus` for OpenCode Go's usage. */
export function proxiedOpenCodeGoUsage(
  send = proxiedUpstreamSend(),
  timeoutMs = KEY_CHECK_TIMEOUT_MS
): KeyStatus {
  return proxiedKeyStatus(`${upstreamFor('opencode-go')}/inference/go/v1/usage`, send, timeoutMs);
}

/**
 * A `GET` of `url` with the key as the bearer, or a `POST` of `body`, through
 * the box's proxy, reading only the status: error text can echo the key.
 */
function proxiedKeyStatus(
  url: string,
  send: UpstreamSend,
  timeoutMs: number,
  body?: string
): KeyStatus {
  return async (key) => {
    const headers = { authorization: `Bearer ${key}`, accept: 'application/json' };
    const { request, response } = await send(new URL(url), {
      method: body === undefined ? 'GET' : 'POST',
      headers:
        body === undefined
          ? headers
          : {
              ...headers,
              'content-type': 'application/json',
              'content-length': Buffer.byteLength(body),
            },
      timeoutMs,
    });
    if (body === undefined) request.end();
    else request.end(body);
    const answer = await response;
    answer.resume();
    return answer.statusCode ?? 0;
  };
}

/**
 * The verdict on a Codex API key: OpenAI's model list, and where that is
 * forbidden (a key without the Models permission), an empty Responses
 * request, the one API Codex calls. Its 400 says the key got past OpenAI's
 * sign-in and permission checks to the request itself.
 */
export async function codexKeyVerdict(
  key: string,
  models: KeyStatus,
  responses: KeyStatus
): Promise<LoginVerdict> {
  let status: number;
  try {
    status = await models(key);
    if (status === 403) {
      status = await responses(key);
      if (status === 400) return 'ok';
    }
  } catch {
    // Never the error: it could carry what was sent.
    return 'unreachable';
  }
  return statusVerdict(status, 'rejected');
}

/** The verdict on a key from the status the provider answered; `forbidden` is what a 403 means. */
async function keyVerdict(
  key: string,
  ask: KeyStatus,
  forbidden: 'rejected' | 'unsubscribed'
): Promise<LoginVerdict> {
  let status: number;
  try {
    status = await ask(key);
  } catch {
    // Never the error: it could carry what was sent.
    return 'unreachable';
  }
  return statusVerdict(status, forbidden);
}

/** The verdict on a key from an HTTP status; `forbidden` is what a 403 means. */
function statusVerdict(status: number, forbidden: 'rejected' | 'unsubscribed'): LoginVerdict {
  if (status >= 200 && status < 300) return 'ok';
  if (status === 401) return 'rejected';
  if (status === 403) return forbidden;
  return 'unreachable';
}
