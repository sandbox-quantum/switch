import { type GoogleCredentials, parseVertexLogin } from '@switch-console/agent-providers';
import type { GivenLogin } from '../sealed-logins';
import { upstreamFor } from './provider-gateway';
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
 * nothing), through its own proxy as the provider gateway's calls go.
 *
 * - `ok`: Google gave a token, or the login isn't a Vertex one.
 * - `rejected`: Google refused the key, or it can't be used to ask at all.
 * - `unreachable`: no answer from Google (or a passing error on its side), so
 *   nothing is known about the key: never reported as ok.
 *
 * Only the verdict comes back: nothing Google said, and nothing of the key.
 */
export type LoginVerdict = 'ok' | 'rejected' | 'unreachable';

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
  openAiModels: OpenAiModels = proxiedOpenAiModels()
): LoginCheck {
  return async (login) => {
    if (login.provider === 'codex' && login.kind === 'api-key')
      return openAiVerdict(login.credential, openAiModels);
    if (login.provider !== 'claude' || login.kind !== 'vertex') return 'ok';
    let source: Pick<VertexTokens, 'token'>;
    try {
      source = tokens(parseVertexLogin(login.credential).credentials);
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
}

/**
 * Lists OpenAI's models with `key`; resolves with the HTTP status OpenAI
 * answered, and throws when no answer came. Replaced in tests.
 */
export type OpenAiModels = (key: string) => Promise<number>;

const OPENAI_CHECK_TIMEOUT_MS = 15_000;

/** `OpenAiModels` through the box's proxy, reading only the status: OpenAI's error text can echo the key. */
export function proxiedOpenAiModels(
  send = proxiedUpstreamSend(),
  timeoutMs = OPENAI_CHECK_TIMEOUT_MS
): OpenAiModels {
  return async (key) => {
    const url = new URL(`${upstreamFor('openai')}/v1/models`);
    const { request, response } = await send(url, {
      method: 'GET',
      headers: { authorization: `Bearer ${key}`, accept: 'application/json' },
      timeoutMs,
    });
    request.end();
    const answer = await response;
    answer.resume();
    return answer.statusCode ?? 0;
  };
}

async function openAiVerdict(key: string, models: OpenAiModels): Promise<LoginVerdict> {
  let status: number;
  try {
    status = await models(key);
  } catch {
    // Never the error: it could carry what was sent.
    return 'unreachable';
  }
  if (status >= 200 && status < 300) return 'ok';
  if (status === 401 || status === 403) return 'rejected';
  return 'unreachable';
}
