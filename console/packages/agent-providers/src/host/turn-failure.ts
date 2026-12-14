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
 * `{"type":"error","error":{"type","message","details":{"error_code"}},"request_id"}`, OpenAI's
 * `{"error":{"message","type","param","code"}}` and Google's
 * `{"error":{"code","message","status"}}`. `exact` is false when the body
 * carries anything else (Google's `details`, say), which is then shown raw.
 */
function readBody(body: unknown): Omit<ProviderError, 'status'> & { status: number | null } {
  if (!isRecord(body)) return { status: null, codes: [], message: '', exact: false };
  const error = body.error;
  if (typeof body.detail === 'string' && onlyKeys(body, ['detail']))
    return { status: null, codes: [], message: body.detail, exact: true };
  if (!isRecord(error)) {
    const message = typeof body.message === 'string' ? body.message : '';
    return { status: null, codes: [], message, exact: false };
  }
  const message = typeof error.message === 'string' ? error.message : '';
  const details = isRecord(error.details) ? error.details : null;
  const codes = [error.type, error.code, error.status, details?.error_code].filter(
    (each): each is string => typeof each === 'string'
  );
  const status = typeof error.code === 'number' ? error.code : null;
  const anthropic =
    body.type === 'error' &&
    onlyKeys(body, ['type', 'error', 'request_id']) &&
    onlyKeys(error, ['type', 'message', 'details']) &&
    (details === null ? error.details === undefined : onlyKeys(details, ['error_code'])) &&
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
  const trimmed = text.trim().replace(/^[A-Z][A-Za-z]*Error: (?!\d{3}\b)/, '');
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

// Each pattern below matches only wording read from a real source, named
// beside it: the CLI's own binary or bundle, its open-source code, or the
// vendor's documented error types and codes. Text nobody has seen a provider
// send is not matched; such an error is shown as it came.

const USAGE_LIMIT_TEXT = new RegExp(
  [
    // Claude Code's and Codex's own words ("You've hit your 5-hour limit",
    // "You’ve hit your usage limit"), and the OpenAI error code Codex reads.
    /you[’']ve hit your (?:[\w-]+ )*limit/,
    /usage_limit_reached/,
    // OpenCode Go's rolling limit (Zen en.ts goSubscriptionRollingLimitExceeded).
    /usage limit reached/,
    // Cursor CLI's bundle.
    /upgrade your plan to continue/,
  ]
    .map((each) => each.source)
    .join('|'),
  'i'
);
const OUT_OF_QUOTA = new RegExp(
  [
    // OpenAI's documented code and message; Codex's own wording of them.
    /insufficient_quota|exceeded your current quota|quota exceeded\. check your plan/,
    // Anthropic's documented billing_error type and spend-cap error code, and
    // Claude Code's "Credit balance is too low".
    /billing_error|enforced_spend_limit_reached|credit balance is too low/,
    // Anthropic's spend limits ("Rate limits" docs): "You have reached your
    // [specified] [workspace] API usage limits".
    /reached your (?:specified )?(?:workspace )?API usage limits/,
    // Codex ("Your workspace is out of credits") and Antigravity ("out of
    // prepaid AI credits", "AI credits balance is too low", "exhausted your quota").
    /out of (?:prepaid AI )?credits|credits balance is too low|exhausted your quota/,
    // OpenCode Zen (en.ts insufficientBalance, workspaceMonthlyLimitReached).
    /insufficient balance|reached its monthly spending limit/,
    // Cursor CLI's bundle.
    /add a payment method to continue/,
  ]
    .map((each) => each.source)
    .join('|'),
  'i'
);
const MODEL_UNAVAILABLE = new RegExp(
  [
    // OpenAI's documented code and message.
    /model_not_found|does not exist or you do not have access/,
    // Codex's tests ("The 'x' model is not supported when using Codex with a
    // ChatGPT account") and OpenCode Zen ("Model x is not supported").
    /model is not supported when using|\bmodel [\w.:/-]+ is not supported/,
    // Antigravity.
    /requested model was not found/,
  ]
    .map((each) => each.source)
    .join('|'),
  'i'
);
const TOO_LARGE = new RegExp(
  [
    // Anthropic's documented request_too_large; Claude Code's "Request too
    // large", "Prompt is too long" and "exceeds 30.000MB limit".
    /request_too_large|request too large|prompt is too long|exceeds [\d.]+ ?mb limit/,
    // OpenAI's documented code and message; Codex's "context window".
    /context_length_exceeded|maximum context length|out of room in the model's context window/,
  ]
    .map((each) => each.source)
    .join('|'),
  'i'
);
const RATE_LIMITED = new RegExp(
  [
    // Anthropic's and OpenAI's documented types; Codex's and OpenCode Zen's
    // "Rate limit exceeded", OpenAI's "Rate limit reached", HTTP 429's reason.
    /rate_limit_error|rate_limit_exceeded|rate limit (?:exceeded|reached)|too many requests/,
  ]
    .map((each) => each.source)
    .join('|'),
  'i'
);
const PERMISSION = new RegExp(
  [
    // Anthropic's documented type, Google's documented status.
    /permission_error|PERMISSION_DENIED/,
    // Codex, for a ChatGPT plan without Codex; Antigravity's VALIDATION_REQUIRED.
    /to use Codex with your ChatGPT plan, upgrade|verification required/,
  ]
    .map((each) => each.source)
    .join('|'),
  'i'
);
const SIGN_IN = new RegExp(
  [
    // Anthropic's and OpenAI's documented types and messages; Claude Code's
    // "Invalid API key · Please run /login"; OpenCode Zen's "Invalid API key.".
    /authentication_error|invalid_api_key|invalid api key|incorrect api key|please run \/login/,
    // Google's documented status.
    /UNAUTHENTICATED/,
    // Codex (login/src/auth/manager.rs).
    /token could not be refreshed/,
    // OpenCode: the AI SDK's "… API key is missing", OpenCode's gateway 401.
    /api key is missing|authentication token may be missing or expired/,
    // Antigravity; Cursor CLI's bundle.
    /authentication (?:expired|required)|please sign in to continue/,
  ]
    .map((each) => each.source)
    .join('|'),
  'i'
);
const OVERLOADED = new RegExp(
  [
    // Anthropic's documented overloaded_error and api_error; OpenCode's
    // "Provider is overloaded".
    /overloaded|api_error/,
    // Codex ("Selected model is at capacity", "experiencing high demand").
    /at capacity|high demand/,
    // Antigravity, for a rate limit and for a model out of capacity alike.
    /high traffic right now/,
  ]
    .map((each) => each.source)
    .join('|'),
  'i'
);
const NETWORK = new RegExp(
  [
    // Node's error codes and messages; Claude Code's "Connection error".
    /econnrefused|econnreset|econnaborted|etimedout|enotfound|eai_again|socket hang up|fetch failed|connection error/,
    // OpenCode (the AI SDK's "Cannot connect to API", its own "Connection reset by server").
    /cannot connect to api|connection reset by server/,
    // Codex (reqwest's "error sending request"); Antigravity.
    /error sending request|network issue connecting/,
  ]
    .map((each) => each.source)
    .join('|'),
  'i'
);

function modelNamed(text: string): string | null {
  const quoted = /\bthe ['"`]([\w.:/-]+)['"`] model\b/i.exec(text);
  if (quoted) return quoted[1]!;
  const labelled = /\bmodels?[: /]+['"`]?([\w.:/-]*\d[\w.:/-]*)['"`]?/i.exec(text);
  return labelled ? labelled[1]!.replace(/[.:]+$/, '') : null;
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
      return 'The conversation is too long for the model. Use `!reset` to start a fresh session, then send your message again.';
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
  if (pattern === null) return unexplainedFailure(text);
  return {
    pattern,
    headline: headlineFor(pattern, input.provider, text, input.usageLimit),
    providerMessage: error.message.trim() || null,
    raw: error.exact ? null : text,
  };
}

/** A failure shown as it came, with no headline: one that did not come from the provider. */
export function unexplainedFailure(message: string | null): TurnFailure {
  const text = message?.trim() ?? '';
  return { pattern: null, headline: null, providerMessage: null, raw: text || null };
}

/**
 * The details under a headline, as room text every platform renders: the
 * provider's own words as a quote, then anything not understood, verbatim, in
 * a code block. Empty when there is nothing to add.
 */
export function failureDetails(failure: TurnFailure, provider: string, limit: number): string {
  const parts: string[] = [];
  if (failure.providerMessage)
    parts.push(`${providerName(provider)} said:\n${quote(cap(failure.providerMessage, limit))}`);
  if (failure.raw) parts.push(codeBlock(cap(failure.raw, limit)));
  return parts.join('\n\n');
}

/**
 * An error nothing here recognised, as it came: a code block when it carries
 * JSON or spans lines, a quote otherwise.
 */
export function rawError(text: string, limit: number): string {
  const capped = cap(text, limit);
  return /[{}\n]/.test(capped) ? codeBlock(capped) : quote(capped);
}

/** Text as a Markdown quote, every line of it. */
export function quote(text: string): string {
  return text
    .split('\n')
    .map((line) => (line.trim() ? `> ${line}` : '>'))
    .join('\n');
}

function codeBlock(text: string): string {
  return `\`\`\`\n${text.replace(/```/g, '`\u200b``')}\n\`\`\``;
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
