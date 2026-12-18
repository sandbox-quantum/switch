import { describe, expect, it } from 'vitest';
import type { TurnErrorKind, UsageLimit } from '../events';
import { explainTurnFailure, failureDetails, readProviderError } from './turn-failure';

function explain(
  message: string | null,
  {
    provider = 'claude',
    errorKind = null,
    usageLimit = null,
  }: { provider?: string; errorKind?: TurnErrorKind | null; usageLimit?: UsageLimit | null } = {}
) {
  return explainTurnFailure({ provider, message, errorKind, usageLimit });
}

describe('readProviderError', () => {
  it('reads an Anthropic error body behind Claude Code’s prefix, exactly', () => {
    expect(
      readProviderError(
        'API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"Slow down."},"request_id":"req_1"}'
      )
    ).toEqual({ status: 429, codes: ['rate_limit_error'], message: 'Slow down.', exact: true });
  });

  it('reads an OpenAI error body behind Codex’s prefix, exactly', () => {
    expect(
      readProviderError(
        'unexpected status 429 Too Many Requests: {"error":{"message":"You exceeded your current quota.","type":"insufficient_quota","param":null,"code":"insufficient_quota"}}'
      )
    ).toEqual({
      status: 429,
      codes: ['insufficient_quota', 'insufficient_quota'],
      message: 'You exceeded your current quota.',
      exact: true,
    });
  });

  it('is not exact for a body with fields it does not know, or text it does not know around it', () => {
    expect(
      readProviderError(
        '{"error":{"code":429,"message":"Quota exceeded.","status":"RESOURCE_EXHAUSTED","details":[{"@type":"x"}]}}'
      )
    ).toMatchObject({ status: 429, message: 'Quota exceeded.', exact: false });
    expect(
      readProviderError(
        'stream broke after retries: {"error":{"message":"Overloaded","type":null}}'
      )
    ).toMatchObject({ message: 'Overloaded', exact: false });
  });

  it('takes plain text as the provider’s message', () => {
    expect(readProviderError('API Error: 401 Invalid bearer token')).toEqual({
      status: 401,
      codes: [],
      message: 'API Error: 401 Invalid bearer token',
      exact: true,
    });
  });
});

describe('explainTurnFailure', () => {
  it('says the usage limit is used up, with when it resets', () => {
    const failure = explain('You’ve hit your 5-hour limit · resets 8:40am', {
      usageLimit: { resetsAt: Date.UTC(2026, 11, 14, 15, 0) },
    });
    expect(failure).toMatchObject({
      pattern: 'usage_limit',
      headline:
        "Claude's usage limit for this account is used up. It resets at 2026-12-14 15:00 UTC; address me again after that, or raise the plan's limit.",
      providerMessage: 'You’ve hit your 5-hour limit · resets 8:40am',
      raw: null,
    });
  });

  it('recognises a usage limit by its wording when the adapter did not', () => {
    expect(
      explain('5-hour usage limit reached. Resets in 2hr 15min.', { provider: 'opencode' }).pattern
    ).toBe('usage_limit');
  });

  it.each([
    [
      '{"error":{"message":"You exceeded your current quota, please check your plan and billing details.","type":"insufficient_quota","param":null,"code":"insufficient_quota"}}',
    ],
    [
      'API Error: 400 {"type":"error","error":{"type":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API."}}',
    ],
    [
      'API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"You have reached your API usage limits: ...","details":{"error_code":"enforced_spend_limit_reached"}},"request_id":"req_1"}',
    ],
  ])('says the account is out of quota or credit: %s', (message) => {
    expect(explain(message).pattern).toBe('out_of_quota');
  });

  it('names the model a plan cannot use', () => {
    const failure = explain(
      "The 'gpt-6.1-sol' model is not supported when using Codex with a ChatGPT account.",
      { provider: 'codex' }
    );
    expect(failure.pattern).toBe('model_unavailable');
    expect(failure.headline).toBe(
      "This Codex account can't use gpt-6.1-sol. Pick another model in the agent's settings."
    );
  });

  it('reads a bare 429 as rate limiting, hiding a body it fully understood', () => {
    const failure = explain(
      'API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"Slow down."}}'
    );
    expect(failure).toMatchObject({
      pattern: 'rate_limited',
      providerMessage: 'Slow down.',
      raw: null,
    });
  });

  it('keeps the raw error when its body has parts it does not know', () => {
    const message =
      '{"error":{"code":503,"message":"The model is overloaded.","status":"UNAVAILABLE","details":[]}}';
    expect(explain(message, { provider: 'antigravity' })).toMatchObject({
      pattern: 'overloaded',
      headline: 'Antigravity is overloaded or having an outage. Try again in a few minutes.',
      providerMessage: 'The model is overloaded.',
      raw: message,
    });
  });

  it.each([
    [
      'API Error: 401 {"type":"error","error":{"type":"authentication_error","message":"OAuth token has expired."}}',
      'sign_in_rejected',
    ],
    ['Invalid API key · Please run /login', 'sign_in_rejected'],
    [
      'API Error: 403 {"type":"error","error":{"type":"permission_error","message":"Not allowed."}}',
      'permission_denied',
    ],
    [
      'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}',
      'overloaded',
    ],
    ['Prompt is too long', 'too_large'],
    ['Connection error. fetch failed: connect ECONNREFUSED 192.0.2.10:443', 'network'],
  ] as const)('recognises %s', (message, pattern) => {
    expect(explain(message).pattern).toBe(pattern);
  });

  it('takes the kind the adapter named by error type, whatever the text', () => {
    expect(explain('Something odd', { errorKind: 'rate_limited' }).pattern).toBe('rate_limited');
  });

  it('does not name a harness that runs any vendor’s models', () => {
    expect(explain('429 Too Many Requests', { provider: 'opencode' }).headline).toMatch(
      /^The model provider is rate-limiting this account/
    );
  });

  it('leaves an error it does not recognise as it came', () => {
    expect(explain('Tool crashed: undefined is not a function')).toEqual({
      pattern: null,
      headline: null,
      providerMessage: null,
      raw: 'Tool crashed: undefined is not a function',
    });
  });
});

describe('failureDetails', () => {
  it('puts the provider’s words, then anything not understood in a code block', () => {
    const message = '{"error":{"code":503,"message":"Busy.","status":"UNAVAILABLE","details":[]}}';
    expect(failureDetails(explain(message, { provider: 'codex' }), 'codex', 1000)).toBe(
      `Codex said:\n> Busy.\n\n\`\`\`\n${message}\n\`\`\``
    );
  });
});

describe('the errors other CLIs send', () => {
  it.each([
    // Antigravity (agy 1.5.30's binary)
    ['You have exhausted your quota on this model.', 'out_of_quota'],
    ['Your AI credits balance is too low to continue.', 'out_of_quota'],
    [
      'Your organization is out of prepaid AI credits. Contact your administrator to add more credits.',
      'out_of_quota',
    ],
    [
      'Our servers are experiencing high traffic right now, please try again in a minute.',
      'overloaded',
    ],
    [
      'The requested model was not found, or your project does not have access to it.',
      'model_unavailable',
    ],
    ['Verification Required', 'permission_denied'],
    ['Authentication expired. Please log back in.', 'sign_in_rejected'],
    ['Authentication required', 'sign_in_rejected'],
    ['There was a network issue connecting to the server, please try again.', 'network'],
    // Codex (openai/codex rust-v0.169.0)
    [
      '{"detail":"The \'gpt-6.1-sol\' model is not supported when using Codex with a ChatGPT account."}',
      'model_unavailable',
    ],
    ['exceeded retry limit, last status: 429 Too Many Requests, request id: req_1', 'rate_limited'],
    ['unexpected status 502 Bad Gateway: Unknown error, url: https://api.example/v1', 'overloaded'],
    ['Selected model is at capacity. Please try a different model.', 'overloaded'],
    ['We’re currently experiencing high demand, which may cause temporary errors.', 'overloaded'],
    ['Quota exceeded. Check your plan and billing details.', 'out_of_quota'],
    [
      'Your workspace is out of credits. Ask your workspace owner to refill in order to continue.',
      'out_of_quota',
    ],
    [
      'To use Codex with your ChatGPT plan, upgrade to Plus: https://chatgpt.com/explore/plus.',
      'permission_denied',
    ],
    [
      'Your access token could not be refreshed because your refresh token has expired. Please log out and sign in again.',
      'sign_in_rejected',
    ],
    // OpenCode 1.19.6 and Zen
    ['Insufficient balance. Manage your billing here: https://opencode.ai/billing', 'out_of_quota'],
    ['Your workspace has reached its monthly spending limit of $50.', 'out_of_quota'],
    ['Model gpt-5-pro is not supported', 'model_unavailable'],
    ['Rate limit exceeded. Please try again later.', 'rate_limited'],
    ['Invalid API key.', 'sign_in_rejected'],
    [
      "Anthropic API key is missing. Pass it using the 'apiKey' parameter or the ANTHROPIC_API_KEY environment variable.",
      'sign_in_rejected',
    ],
    [
      'Cannot connect to API: Unable to connect. Is the computer able to access the url?',
      'network',
    ],
    ['Connection reset by server', 'network'],
    // Cursor CLI's bundle
    ['Upgrade your plan to continue', 'usage_limit'],
    ['Add a payment method to continue', 'out_of_quota'],
    ['Please sign in to continue', 'sign_in_rejected'],
  ] as const)('recognises %s', (message, pattern) => {
    expect(explain(message).pattern).toBe(pattern);
  });

  it('leaves the error class out of the provider’s words', () => {
    expect(explain('APIError: Overloaded').providerMessage).toBe('Overloaded');
  });

  it('names the model OpenCode Zen does not offer', () => {
    expect(explain('Model gpt-5-pro is not supported', { provider: 'opencode' }).headline).toBe(
      "This model provider account can't use gpt-5-pro. Pick another model in the agent's settings."
    );
  });

  it('reads Google’s per-minute 429 as rate limiting, not as out of credit', () => {
    expect(
      explain(
        '{"error":{"code":429,"message":"Quota exceeded for quota metric \'Generate Content API requests per minute\'.","status":"RESOURCE_EXHAUSTED"}}'
      ).pattern
    ).toBe('rate_limited');
  });

  it('does not guess at wording no provider was seen to send', () => {
    expect(explain('The usage limit has been reached').pattern).toBeNull();
    expect(explain('dial tcp 192.0.2.10:443: connect: connection refused').pattern).toBeNull();
    expect(explain('could not render the context window panel').pattern).toBeNull();
    expect(explain('git push failed: token expired for remote origin').pattern).toBeNull();
  });
});
