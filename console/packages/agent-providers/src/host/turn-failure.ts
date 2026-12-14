import type { TurnErrorKind, UsageLimit } from '../events';

/**
 * A failed turn, explained for the people in the room. `headline` is a plain
 * sentence for an error that matched one of the patterns below, null for one
 * that did not. `providerMessage` is the provider's own human-readable words,
 * pulled out of the error it sent. `raw` is the error exactly as it came, kept
 * whenever any of it did not match a shape read here (unknown JSON fields, text
 * around the JSON): nothing that was not understood is ever dropped.
 */
export type TurnFailure = {
  pattern: TurnFailurePattern | null;
  headline: string | null;
  providerMessage: string | null;
  raw: string | null;
};

export type TurnFailurePattern =
  | 'usage_limit'
  | 'out_of_quota'
  | 'model_unavailable'
  | 'too_large'
  | 'rate_limited'
  | 'permission_denied'
  | 'sign_in_rejected'
  | 'overloaded'
  | 'network';

/** An error the provider sent, read as far as its shape is one known here. */
type ProviderError = {
  status: number | null;
  /** The provider's error type or code words, such as `rate_limit_error` or `insufficient_quota`. */
  codes: string[];
  message: string;
  /** Whether every part of the text was read: a known prefix, and JSON of a known shape or plain text. */
  exact: boolean;
};

/**
 * What the CLIs put before the JSON body of an API error: Claude Code's
 * `API Error: 429 `, Codex's `unexpected status 429 Too Many Requests: `, or a
 * bare status.
 */
const PREFIX =
  /^(?:(?:API )?Error:\s*)?(?:unexpected status\s+)?(?:(\d{3})(?:\s+[A-Z][A-Za-z ]*?)?)?:?\s*$/;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function onlyKeys(value: Record<string, unknown>, allowed: readonly string[]): boolean {
  return Object.keys(value).every((key) => allowed.includes(key));
}

function stringOrNull(value: unknown): boolean {
  return value === undefined || value === null || typeof value === 'string';
}

/**
 * The parts of a JSON error body: Anthropic's
 * `{"type":"error","error":{"type","message"},"request_id"}`, OpenAI's
 * `{"error":{"message","type","param","code"}}` and Google's
 * `{"error":{"code","message","status"}}`. `exact` is false when the body
 * carries anything else (Google's `details`, say), which is then shown raw.
 */
function readBody(body: unknown): Omit<ProviderError, 'status'> & { status: number | null } {
  if (!isRecord(body)) return { status: null, codes: [], message: '', exact: false };
  const error = body.error;
  if (!isRecord(error)) {
    const message = typeof body.message === 'string' ? body.message : '';
    return { status: null, codes: [], message, exact: false };
  }
  const message = typeof error.message === 'string' ? error.message : '';
  const codes = [error.type, error.code, error.status].filter(
    (each): each is string => typeof each === 'string'
  );
  const status = typeof error.code === 'number' ? error.code : null;
  const anthropic =
    body.type === 'error' &&
    onlyKeys(body, ['type', 'error', 'request_id']) &&
    onlyKeys(error, ['type', 'message']) &&
    typeof error.type === 'string';
  const openai =
    onlyKeys(body, ['error']) &&
    onlyKeys(error, ['message', 'type', 'param', 'code']) &&
    stringOrNull(error.type) &&
    stringOrNull(error.param) &&
    stringOrNull(error.code);
  const google =
    onlyKeys(body, ['error']) &&
    onlyKeys(error, ['code', 'message', 'status']) &&
    typeof error.code === 'number';
  return {
    status,
    codes,
    message,
    exact: typeof error.message === 'string' && (anthropic || openai || google),
  };
}

export function readProviderError(text: string): ProviderError {
  const trimmed = text.trim();
  const brace = trimmed.indexOf('{');
  if (brace >= 0 && trimmed.endsWith('}')) {
    let body: unknown;
    try {
      body = JSON.parse(trimmed.slice(brace));
    } catch {
      body = undefined;
    }
    if (body !== undefined) {
      const prefix = PREFIX.exec(trimmed.slice(0, brace));
      const read = readBody(body);
      const status = prefix?.[1] ? Number(prefix[1]) : read.status;
      return { ...read, status, exact: read.exact && prefix !== null };
    }
  }
  const status = /^(?:(?:API )?Error:\s*)?(?:unexpected status\s+)?(\d{3})\b/.exec(trimmed);
  return { status: status ? Number(status[1]) : null, codes: [], message: trimmed, exact: true };
}

const USAGE_LIMIT_TEXT =
  /usage limit (?:reached|exceeded)|hit your (?:[\w-]+ )*limit|usage_limit_exceeded|usageLimitExceeded/i;
const OUT_OF_QUOTA =
  /insufficient_quota|exceeded your current quota|credit balance is too low|billing_hard_limit|out of credits|RESOURCE_EXHAUSTED/i;
const MODEL_UNAVAILABLE =
  /model_not_found|model_not_in_accessible_catalog|model is not supported when using|does not have access to (?:the )?model|model: [\w.:/-]+ (?:not found|does not exist)/i;
const TOO_LARGE =
  /request_too_large|request too large|exceeds [\d.]+ ?mb limit|prompt is too long|context_length_exceeded|maximum context length|context window/i;
const RATE_LIMITED =
  /rate_limit_error|rate_limit_exceeded|rate[ -]limit(?:ed)?\b|too many requests/i;
const PERMISSION = /permission_error|permission_denied|\bforbidden\b/i;
const SIGN_IN =
  /authentication_error|invalid_api_key|invalid x-api-key|invalid api key|incorrect api key|oauth token has expired|token (?:has )?expired|please run \/login|not (?:logged|signed) in|unauthenticated/i;
const OVERLOADED =
  /overloaded_error|overloaded|service unavailable|api_error|internal server error/i;
const NETWORK =
  /econnrefused|econnreset|econnaborted|etimedout|enotfound|eai_again|socket hang up|fetch failed/i;

function modelNamed(text: string): string | null {
  const quoted = /\bthe ['"`]([\w.:/-]+)['"`] model\b/i.exec(text);
  if (quoted) return quoted[1]!;
  const labelled = /\bmodel[: ]+['"`]?([\w.:/-]*\d[\w.:/-]*)['"`]?/i.exec(text);
  return labelled ? labelled[1]! : null;
}

function patternOf(
  error: ProviderError,
  kind: TurnErrorKind | null,
  usageLimit: UsageLimit | null
): TurnFailurePattern | null {
  if (usageLimit !== null) return 'usage_limit';
  const words = [...error.codes, error.message].join(' ');
  if (USAGE_LIMIT_TEXT.test(words)) return 'usage_limit';
  if (OUT_OF_QUOTA.test(words)) return 'out_of_quota';
  if (MODEL_UNAVAILABLE.test(words)) return 'model_unavailable';
  if (kind === 'too_large' || error.status === 413 || TOO_LARGE.test(words)) return 'too_large';
  if (kind === 'rate_limited' || error.status === 429 || RATE_LIMITED.test(words))
    return 'rate_limited';
  if (error.status === 403 || PERMISSION.test(words)) return 'permission_denied';
  if (kind === 'auth' || error.status === 401 || SIGN_IN.test(words)) return 'sign_in_rejected';
  if (
    kind === 'overloaded' ||
    (error.status !== null && error.status >= 500) ||
    OVERLOADED.test(words)
  )
    return 'overloaded';
  if (kind === 'network' || NETWORK.test(words)) return 'network';
  return null;
}

/**
 * Who stands behind a provider's errors, as a person in the room would name
 * it. Harnesses that run any vendor's models (OpenCode, Goose, Pi, ...) are
 * not named: the limit or outage is the model vendor's, not theirs.
 */
const PROVIDER_NAMES: Record<string, string> = {
  claude: 'Claude',
  codex: 'Codex',
  antigravity: 'Antigravity',
  cursor: 'Cursor',
  copilot: 'GitHub Copilot',
  junie: 'Junie',
  kiro: 'Kiro',
  'mistral-vibe': 'Mistral',
  qwen: 'Qwen',
  'deepseek-harness': 'DeepSeek',
};

const UNNAMED = 'The model provider';

export function providerName(provider: string): string {
  return PROVIDER_NAMES[provider] ?? UNNAMED;
}

function formatResetTime(epochMs: number): string {
  const iso = new Date(epochMs).toISOString();
  return `${iso.slice(0, 10)} ${iso.slice(11, 16)} UTC`;
}

function headlineFor(
  pattern: TurnFailurePattern,
  provider: string,
  text: string,
  usageLimit: UsageLimit | null
): string {
  const who = providerName(provider);
  const whose = who === UNNAMED ? "The model provider's" : `${who}'s`;
  switch (pattern) {
    case 'usage_limit': {
      const resets =
        usageLimit?.resetsAt != null
          ? ` It resets at ${formatResetTime(usageLimit.resetsAt)}; address me again after that, or raise the plan's limit.`
          : " Address me again after it resets, or raise the plan's limit.";
      return `${whose} usage limit for this account is used up.${resets}`;
    }
    case 'out_of_quota':
      return `The ${who === UNNAMED ? 'model provider' : who} account is out of quota or credit. Its owner needs to add credit or upgrade the plan; retrying won't help until then.`;
    case 'model_unavailable': {
      const model = modelNamed(text);
      return `This ${who === UNNAMED ? 'model provider' : who} account can't use ${model ?? 'the model this agent runs'}. Pick another model in the agent's settings.`;
    }
    case 'too_large':
      return 'The conversation is too long for the model. Use !reset to start a fresh session, then send your message again.';
    case 'rate_limited':
      return `${who} is rate-limiting this account. This usually clears within a minute; if it keeps happening, the subscription's usage limit has probably been reached.`;
    case 'permission_denied':
      return `${who} refused this account access. Check the account's plan or organisation settings.`;
    case 'sign_in_rejected':
      return `${who} rejected the agent's sign-in. The agent's owner needs to sign in again on its machine.`;
    case 'overloaded':
      return `${who} is overloaded or having an outage. Try again in a few minutes.`;
    case 'network':
      return `The agent couldn't reach ${who === UNNAMED ? 'the model provider' : who}: a network problem on its machine. Try again.`;
  }
}

/**
 * Explains a failed turn from the provider's error, the kind its adapter
 * named by an error type or status (not one guessed from the text), and any
 * usage limit it recognised.
 */
export function explainTurnFailure(input: {
  provider: string;
  message: string | null;
  errorKind: TurnErrorKind | null;
  usageLimit: UsageLimit | null;
}): TurnFailure {
  const text = input.message?.trim() ?? '';
  const error = readProviderError(text);
  const pattern = patternOf(error, input.errorKind, input.usageLimit);
  if (pattern === null)
    return { pattern: null, headline: null, providerMessage: null, raw: text || null };
  return {
    pattern,
    headline: headlineFor(pattern, input.provider, text, input.usageLimit),
    providerMessage: error.message.trim() || null,
    raw: error.exact ? null : text,
  };
}

/**
 * The details under a headline, as room text every platform renders: the
 * provider's own words, then anything not understood, verbatim in a code
 * block. Empty when there is nothing to add.
 */
export function failureDetails(failure: TurnFailure, provider: string, limit: number): string {
  const parts: string[] = [];
  if (failure.providerMessage)
    parts.push(`${providerName(provider)} said: ${cap(failure.providerMessage, limit)}`);
  if (failure.raw)
    parts.push(`\`\`\`\n${cap(failure.raw, limit).replace(/```/g, '`\u200b``')}\n\`\`\``);
  return parts.join('\n\n');
}

export function cap(text: string, limit: number): string {
  const characters = Array.from(text);
  return characters.length <= limit
    ? text
    : `${characters
        .slice(0, limit - 1)
        .join('')
        .trimEnd()}…`;
}
