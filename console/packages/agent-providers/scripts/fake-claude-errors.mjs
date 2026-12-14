#!/usr/bin/env node
// A stand-in for the `claude` CLI whose every chat turn fails, cycling through
// the errors below, so the failure messages can be seen in Console and in the
// room without a real provider. Point Console at it by putting it on the PATH
// as `claude` (a symlink named `claude` in a directory ahead of the real one).
//
//   FAKE_CLAUDE_ERROR=<name>   always fail with that error
//   FAKE_CLAUDE_STATE=<file>   where the next index is kept (default: $TMPDIR/fake-claude-errors.idx)
//
// Sign-in checks (`claude auth status`, `claude -p ... --output-format json`)
// and `claude --version` answer as a working, signed-in Claude Code would.

import { randomUUID } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';

const VERSION = '2.1.999';
const MODEL = 'claude-sonnet-4-5';

function apiError(status, type, message, requestId, extra = {}, errorExtra = {}) {
  return `API Error: ${status} ${JSON.stringify({ type: 'error', error: { type, message, ...errorExtra }, request_id: requestId, ...extra })}`;
}

function resetLabel(epochMs) {
  const date = new Date(epochMs);
  const hours = date.getHours();
  const minutes = String(date.getMinutes()).padStart(2, '0');
  return `${hours % 12 || 12}:${minutes}${hours < 12 ? 'am' : 'pm'}`;
}

// Each case: the assistant text the CLI writes in place of a reply, the error
// it flags on that message, the API status behind it, and whether a rejected
// rate_limit_event precedes it. `errorsOnly` is a turn that fails inside the
// CLI rather than at the API: no assistant message, the reason in `errors`.
const CASES = {
  // A ramp limit: Anthropic's documented 429 `rate_limit_error` with error
  // code `ramp_limit_exceeded` ("Rate limits" docs). The docs give no
  // wording for its message, so this one is a placeholder; nothing reads it.
  rate_limited: () => ({
    text: apiError(
      429,
      'rate_limit_error',
      'Ramp limit exceeded.',
      'req_011CXYZ',
      {},
      {
        details: { error_code: 'ramp_limit_exceeded' },
      }
    ),
    error: 'rate_limit',
    status: 429,
  }),
  usage_limit: () => {
    const resetsAt = Date.now() + 60 * 60 * 1000;
    return {
      text: `You've hit your 5-hour limit · resets ${resetLabel(resetsAt)}`,
      error: 'rate_limit',
      status: 429,
      rateLimit: {
        status: 'rejected',
        resetsAt: Math.floor(resetsAt / 1000),
        rateLimitType: 'five_hour',
        utilization: 1,
        isUsingOverage: false,
        overageStatus: 'rejected',
        overageDisabledReason: 'org_level_disabled',
      },
    };
  },
  out_of_quota: () => ({
    text: apiError(
      400,
      'invalid_request_error',
      'Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.',
      'req_011CABC'
    ),
    error: 'billing_error',
    status: 400,
  }),
  // Claude Code's own words for a rejected key (in its binary).
  sign_in: () => ({
    text: 'Invalid API key · Please run /login',
    error: 'authentication_failed',
    status: 401,
  }),
  overloaded: () => ({
    text: apiError(529, 'overloaded_error', 'Overloaded', 'req_011CGHI'),
    error: 'overloaded',
    status: 529,
  }),
  too_large: () => ({
    text: apiError(
      400,
      'invalid_request_error',
      'prompt is too long: 215000 tokens > 200000 maximum',
      'req_011CJKL'
    ),
    error: 'invalid_request',
    status: 400,
  }),
  // The monthly spend cap, exactly as Anthropic's "Rate limits" docs show it.
  spend_cap: () => ({
    text: apiError(
      429,
      'rate_limit_error',
      "You have reached your API usage limits: your organization has crossed its monthly API usage threshold, set based on your organization's API tier. You will regain access on 2026-09-01 at 00:00 UTC.",
      'req_018EeWyXxfu5pfWkrYcMdjWG',
      {},
      { details: { error_code: 'enforced_spend_limit_reached' } }
    ),
    error: 'rate_limit',
    status: 429,
  }),
  network: () => ({
    text: 'Connection error. fetch failed: connect ECONNREFUSED 192.0.2.10:443',
    error: 'unknown',
    status: null,
  }),
  unknown: () => ({
    errorsOnly: "Tool runner crashed: undefined is not a function (reading 'map')",
  }),
};
const ORDER = Object.keys(CASES);

if (process.env.FAKE_CLAUDE_ERROR && !(process.env.FAKE_CLAUDE_ERROR in CASES)) {
  process.stderr.write(
    `FAKE_CLAUDE_ERROR=${process.env.FAKE_CLAUDE_ERROR} is not one of: ${ORDER.join(', ')}\n`
  );
  process.exit(2);
}

const STATE_FILE = process.env.FAKE_CLAUDE_STATE || join(tmpdir(), 'fake-claude-errors.idx');

function nextCase() {
  const forced = process.env.FAKE_CLAUDE_ERROR;
  if (forced) return forced;
  let index = 0;
  try {
    index = Number.parseInt(readFileSync(STATE_FILE, 'utf8'), 10) || 0;
  } catch {
    index = 0;
  }
  const name = ORDER[((index % ORDER.length) + ORDER.length) % ORDER.length];
  writeFileSync(STATE_FILE, String((index + 1) % ORDER.length));
  return name;
}

const ZERO_USAGE = {
  input_tokens: 0,
  output_tokens: 0,
  cache_creation_input_tokens: 0,
  cache_read_input_tokens: 0,
  server_tool_use: { web_search_requests: 0, web_fetch_requests: 0 },
  service_tier: 'standard',
};

function write(message) {
  process.stdout.write(`${JSON.stringify(message)}\n`);
}

const args = process.argv.slice(2);

if (args.includes('--version') || args.includes('-v')) {
  process.stdout.write(`${VERSION} (Claude Code)\n`);
  process.exit(0);
}

if (args[0] === 'auth' && args[1] === 'status') {
  write({
    loggedIn: true,
    authMethod: 'claude.ai',
    apiProvider: 'firstParty',
    email: 'fake@example.com',
    orgId: '00000000-0000-0000-0000-000000000000',
    orgName: 'Fake organization',
    subscriptionType: 'max',
  });
  process.exit(0);
}

if (args.includes('-p') || args.includes('--print')) {
  if (
    args.includes('--input-format') &&
    args[args.indexOf('--input-format') + 1] === 'stream-json'
  ) {
    // Streaming print mode is the session protocol below.
  } else {
    write({
      type: 'result',
      subtype: 'success',
      is_error: false,
      duration_ms: 812,
      duration_api_ms: 790,
      num_turns: 1,
      result: 'OK',
      stop_reason: 'end_turn',
      session_id: randomUUID(),
      total_cost_usd: 0,
      usage: ZERO_USAGE,
      modelUsage: {},
      permission_denials: [],
      uuid: randomUUID(),
    });
    process.exit(0);
  }
}

if (!(args.includes('--input-format') && args.includes('stream-json'))) {
  process.stderr.write(
    `fake-claude-errors: only --version, auth status, -p and the stream-json session protocol are faked (got: ${args.join(' ')})\n`
  );
  process.exit(1);
}

// The session protocol the Agent SDK speaks over stdin/stdout.

function argValue(name) {
  for (let i = 0; i < args.length; i++) {
    if (args[i] === name) return args[i + 1];
    if (args[i].startsWith(`${name}=`)) return args[i].slice(name.length + 1);
  }
  return undefined;
}

const sessionId = argValue('--session-id') ?? argValue('--resume') ?? randomUUID();
const cwd = process.cwd();
let initSent = false;
const costSoFar = 0;

function sendInit() {
  write({
    type: 'system',
    subtype: 'init',
    cwd,
    session_id: sessionId,
    tools: [],
    mcp_servers: [],
    model: argValue('--model') ?? MODEL,
    permissionMode: argValue('--permission-mode') ?? 'default',
    slash_commands: [],
    apiKeySource: 'none',
    claude_code_version: VERSION,
    output_style: 'default',
    agents: [],
    skills: [],
    plugins: [],
    uuid: randomUUID(),
  });
}

function failTurn(userUuid) {
  if (!initSent) {
    sendInit();
    initSent = true;
  }
  const name = nextCase();
  const spec = CASES[name]();
  process.stderr.write(`fake-claude-errors: failing this turn with ${name}\n`);
  const started = Date.now();
  const binding = userUuid ? { user_message_uuid: userUuid, user_message_uuids: [userUuid] } : {};

  if (spec.errorsOnly) {
    write({
      type: 'result',
      subtype: 'error_during_execution',
      is_error: true,
      duration_ms: Date.now() - started,
      duration_api_ms: 0,
      num_turns: 0,
      stop_reason: null,
      session_id: sessionId,
      total_cost_usd: costSoFar,
      usage: ZERO_USAGE,
      modelUsage: {},
      permission_denials: [],
      errors: [spec.errorsOnly],
      ...binding,
      uuid: randomUUID(),
    });
    return;
  }

  if (spec.rateLimit) {
    write({
      type: 'rate_limit_event',
      rate_limit_info: spec.rateLimit,
      uuid: randomUUID(),
      session_id: sessionId,
    });
  }
  write({
    type: 'assistant',
    message: {
      id: randomUUID(),
      container: null,
      model: '<synthetic>',
      role: 'assistant',
      stop_reason: 'stop_sequence',
      stop_sequence: '',
      type: 'message',
      usage: ZERO_USAGE,
      content: [{ type: 'text', text: spec.text }],
      context_management: null,
    },
    parent_tool_use_id: null,
    session_id: sessionId,
    uuid: randomUUID(),
    error: spec.error,
    ...binding,
  });
  write({
    type: 'result',
    subtype: 'success',
    is_error: true,
    api_error_status: spec.status,
    duration_ms: Date.now() - started,
    duration_api_ms: 0,
    num_turns: 1,
    result: spec.text,
    stop_reason: 'stop_sequence',
    session_id: sessionId,
    total_cost_usd: costSoFar,
    usage: ZERO_USAGE,
    modelUsage: {},
    permission_denials: [],
    terminal_reason: 'api_error',
    ...binding,
    uuid: randomUUID(),
  });
}

function controlResponse(requestId, response) {
  write({
    type: 'control_response',
    response: { subtype: 'success', request_id: requestId, response },
  });
}

function handleControlRequest(message) {
  const request = message.request ?? {};
  switch (request.subtype) {
    case 'initialize':
      controlResponse(message.request_id, {
        commands: [],
        agents: [],
        output_style: 'default',
        available_output_styles: ['default'],
        models: [
          {
            value: 'default',
            displayName: 'Default (recommended)',
            description: 'Fake model for failure testing',
          },
        ],
        account: {
          email: 'fake@example.com',
          organization: 'Fake organization',
          subscriptionType: 'max',
          tokenSource: 'claude.ai',
          apiKeySource: 'none',
        },
        ...(request.hooks ? { hooks_applied: true } : {}),
      });
      return;
    case 'get_context_usage':
      controlResponse(message.request_id, { totalTokens: 0, maxTokens: 200000 });
      return;
    case 'mcp_status':
      controlResponse(message.request_id, { mcpServers: [] });
      return;
    default:
      controlResponse(message.request_id, {});
  }
}

const lines = createInterface({ input: process.stdin });
lines.on('line', (line) => {
  if (!line.trim()) return;
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    process.stderr.write(`fake-claude-errors: ignoring a line that is not JSON: ${line}\n`);
    return;
  }
  if (message.type === 'control_request') handleControlRequest(message);
  else if (message.type === 'user') failTurn(message.uuid);
});
lines.on('close', () => process.exit(0));
