#!/usr/bin/env node
// A stand-in for the `codex` CLI whose every chat turn fails, cycling through
// the errors below, so the failure messages can be seen in Console and in the
// room without a real provider. Point Console at it by putting it on the PATH
// as `codex` (a symlink named `codex` in a directory ahead of the real one).
//
//   FAKE_CODEX_ERROR=<name>   always fail with that error
//   FAKE_CODEX_STATE=<file>   where the next index is kept (default: $TMPDIR/fake-codex-errors.idx)
//
// `codex --version`, `codex login status` and the sign-in check Switch makes
// over `codex app-server` (initialize, account/read, config/read) answer as a
// working Codex signed in with ChatGPT would. That check also looks for an
// auth.json in the Codex home `initialize` names, so this fake names a home
// of its own under $TMPDIR holding a placeholder auth.json with no tokens in
// it. A session started on it gets as far as `turn/start`, then the turn fails
// with an `error` notification and a failed `turn/completed`, as Codex sends
// them once it has given up, after the retry notices Codex sends first for an
// error it retries. The `network` case never fails: like Codex offline, it
// keeps retrying until `turn/interrupt`.

import { randomUUID } from 'node:crypto';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';

const VERSION = '0.169.0';
const MODELS = [
  {
    model: 'gpt-5.1-codex',
    displayName: 'gpt-5.1-codex',
    description: 'Fake model for failure testing',
    isDefault: true,
  },
  {
    model: 'gpt-5.1-codex-mini',
    displayName: 'gpt-5.1-codex-mini',
    description: 'Fake smaller model for failure testing',
    isDefault: false,
  },
];

function clockLabel(epochMs) {
  const date = new Date(epochMs);
  const hours = date.getHours();
  const minutes = String(date.getMinutes()).padStart(2, '0');
  return `${hours % 12 || 12}:${minutes} ${hours < 12 ? 'AM' : 'PM'}`;
}

const RESPONSES_URL = 'https://chatgpt.com/backend-api/codex/responses';
// std::io::Error's text for ECONNREFUSED: errno 61 on macOS, 111 on Linux.
const CONNECTION_REFUSED = `Connection refused (os error ${process.platform === 'linux' ? 111 : 61})`;
const STREAM_RETRIES = 5;

// Each case is the turn error Codex puts on both the `error` notification and
// the failed turn: `message` is CodexErr's Display, `codexErrorInfo` what
// `CodexErr::to_codex_protocol_error` makes of it, both read from openai/codex
// at rust-v0.169.0 (protocol/src/error.rs, codex-api/src/api_bridge.rs). Only
// errors Codex words itself, or passes on in a shape its own tests use, are
// here. `retried` marks an error core retries before giving up
// (core/src/responses_retry.rs): each retry is an `error` notification with
// `willRetry: true`. `before` is any notification sent ahead of the error.
const CASES = {
  // A 429 that is not a usage limit or quota: no retry without Retry-After.
  rate_limited: () => ({
    message: 'exceeded retry limit, last status: 429 Too Many Requests, request id: req_fake0001',
    codexErrorInfo: { responseTooManyFailedAttempts: { httpStatusCode: 429 } },
  }),
  // A `rate_limit_exceeded` response.failed event, worded as in
  // codex-api/src/sse/responses.rs's test.
  rate_limited_in_stream: () => {
    const message =
      'rate limit exceeded: Rate limit reached for gpt-5.1 in organization org-AAA on tokens per min (TPM): Limit 30000, Used 22999, Requested 12528. Please try again in 11.054s. Visit https://platform.openai.com/account/rate-limits to learn more.';
    return {
      message,
      codexErrorInfo: 'rateLimitExceeded',
      retried: { additionalDetails: message, httpStatusCode: null },
    };
  },
  // `usage_limit_reached` for a Plus plan. The reset time is in the words
  // only (local time, `%-I:%M %p` on the same day); the structured one comes in
  // the `account/rateLimits/updated` Codex sends first when the 429 carried
  // x-codex-* rate-limit headers.
  usage_limit: () => {
    const resetsAt = Date.now() + 60 * 60 * 1000;
    return {
      message: `You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at ${clockLabel(resetsAt)}.`,
      codexErrorInfo: 'usageLimitExceeded',
      before: [
        {
          method: 'account/rateLimits/updated',
          params: {
            rateLimits: {
              limitId: 'codex',
              limitName: null,
              normalModelSlug: null,
              primary: {
                usedPercent: 100,
                windowDurationMins: 300,
                resetsAt: Math.floor(resetsAt / 1000),
              },
              secondary: {
                usedPercent: 42,
                windowDurationMins: 10080,
                resetsAt: Math.floor((Date.now() + 5 * 24 * 60 * 60 * 1000) / 1000),
              },
              credits: null,
              individualLimit: null,
              spendControlReached: null,
              planType: 'plus',
              rateLimitReachedType: null,
            },
          },
        },
      ],
    };
  },
  // `insufficient_quota` and the other spend codes: Codex's own words, and the
  // same codexErrorInfo as a usage limit.
  out_of_quota: () => ({
    message: 'Quota exceeded. Check your plan and billing details.',
    codexErrorInfo: 'usageLimitExceeded',
  }),
  usage_not_included: () => ({
    message:
      'To use Codex with your ChatGPT plan, upgrade to Plus: https://chatgpt.com/explore/plus.',
    codexErrorInfo: 'usageLimitExceeded',
  }),
  workspace_out_of_credits: () => ({
    message:
      'Your workspace is out of credits. Ask your workspace owner to refill in order to continue.',
    codexErrorInfo: 'usageLimitExceeded',
  }),
  // A 400 is passed on as its raw body with no prefix. The body is the one
  // core/tests/suite/compact.rs uses for a model a ChatGPT account cannot use.
  model_unavailable: (session) => ({
    message: JSON.stringify({
      detail: `The '${session.model}' model is not supported when using Codex with a ChatGPT account.`,
    }),
    codexErrorInfo: 'other',
  }),
  // A 401 whose token refresh then failed (login/src/auth/manager.rs).
  sign_in_rejected: () => ({
    message:
      'Your access token could not be refreshed because your refresh token has expired. Please log out and sign in again.',
    codexErrorInfo: 'unauthorized',
  }),
  // A 503 with code `server_is_overloaded`: no retry without Retry-After.
  overloaded: () => ({
    message: 'Selected model is at capacity. Please try a different model.',
    codexErrorInfo: 'serverOverloaded',
  }),
  // A 500.
  high_demand: () => {
    const message = 'We’re currently experiencing high demand, which may cause temporary errors.';
    return {
      message,
      codexErrorInfo: 'internalServerError',
      retried: { additionalDetails: message, httpStatusCode: null },
    };
  },
  // Any other 5xx, here with an empty body.
  bad_gateway: () => {
    const message = `unexpected status 502 Bad Gateway: Unknown error, url: ${RESPONSES_URL}`;
    return {
      message,
      codexErrorInfo: { httpConnectionFailed: { httpStatusCode: 502 } },
      retried: { additionalDetails: message, httpStatusCode: 502 },
    };
  },
  too_large: () => ({
    message:
      "Codex ran out of room in the model's context window. Start a new thread or clear earlier history before retrying.",
    codexErrorInfo: 'contextWindowExceeded',
  }),
  // No network: the turn never fails. Codex retries the WebSocket five times,
  // falls back to HTTPS, then retries the connection without end
  // (`unbounded_connection_retries`, on by default) until the turn is
  // interrupted.
  network: () => ({ offline: true }),
  unknown: () => ({
    message: 'internal error; agent loop died unexpectedly',
    codexErrorInfo: 'internalServerError',
  }),
};
const ORDER = Object.keys(CASES);

if (process.env.FAKE_CODEX_ERROR && !(process.env.FAKE_CODEX_ERROR in CASES)) {
  process.stderr.write(
    `FAKE_CODEX_ERROR=${process.env.FAKE_CODEX_ERROR} is not one of: ${ORDER.join(', ')}\n`
  );
  process.exit(2);
}

const STATE_FILE = process.env.FAKE_CODEX_STATE || join(tmpdir(), 'fake-codex-errors.idx');

function nextCase() {
  const forced = process.env.FAKE_CODEX_ERROR;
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

const args = process.argv.slice(2);

if (args.includes('--version') || args.includes('-V')) {
  process.stdout.write(`codex-cli ${VERSION}\n`);
  process.exit(0);
}

if (args[0] === 'login' && args[1] === 'status') {
  process.stderr.write('Logged in using ChatGPT\n');
  process.exit(0);
}

if (!args.includes('app-server')) {
  process.stderr.write(
    `fake-codex-errors: only --version, login status and app-server are faked (got: ${args.join(' ')})\n`
  );
  process.exit(1);
}

// The `codex app-server` protocol: newline-delimited JSON-RPC over stdio.

/** The home the sign-in check reads auth.json from. Placeholder only: no tokens. */
function fakeHome() {
  const home = join(tmpdir(), 'fake-codex-errors-home');
  mkdirSync(home, { recursive: true, mode: 0o700 });
  writeFileSync(
    join(home, 'auth.json'),
    `${JSON.stringify({ auth_mode: 'chatgpt', OPENAI_API_KEY: null, tokens: null, last_refresh: null })}\n`,
    { mode: 0o600 }
  );
  return home;
}

const ephemeral = args.some(
  (arg) => arg.replace(/\s/g, '') === 'cli_auth_credentials_store="ephemeral"'
);
const session = {
  threadId: null,
  model: MODELS.find((m) => m.isDefault).model,
  cwd: process.cwd(),
};
let turnSeq = 0;

function write(message) {
  process.stdout.write(`${JSON.stringify({ jsonrpc: '2.0', ...message })}\n`);
}
const notify = (method, params) => write({ method, params });
const respond = (id, result) => write({ id, result });
const refuse = (id, code, message) => write({ id, error: { code, message } });

function thread(id) {
  const now = Math.floor(Date.now() / 1000);
  return {
    id,
    preview: '',
    ephemeral: false,
    modelProvider: 'openai',
    createdAt: now,
    updatedAt: now,
    status: { type: 'idle' },
    path: null,
    cwd: session.cwd,
    cliVersion: VERSION,
    source: 'appServer',
    gitInfo: null,
    turns: [],
  };
}

function openThread(id, params) {
  session.threadId = id;
  if (typeof params.model === 'string') session.model = params.model;
  if (typeof params.cwd === 'string') session.cwd = params.cwd;
  return {
    thread: thread(id),
    model: session.model,
    modelProvider: 'openai',
    cwd: session.cwd,
    approvalPolicy: params.approvalPolicy ?? 'on-request',
    sandbox: {
      type: 'workspaceWrite',
      writableRoots: [],
      networkAccess: false,
    },
    reasoningEffort: 'medium',
  };
}

function modelEntry(entry) {
  return {
    id: entry.model,
    model: entry.model,
    displayName: entry.displayName,
    description: entry.description,
    supportedReasoningEfforts: ['low', 'medium', 'high'].map((reasoningEffort) => ({
      reasoningEffort,
      description: reasoningEffort,
    })),
    defaultReasoningEffort: 'medium',
    isDefault: entry.isDefault,
  };
}

/** The turn being failed, so `turn/interrupt` can end it. */
let running = null;

/**
 * What `Session::notify_stream_error` sends for a retry: `error` with
 * `willRetry: true`, the error's Display as `additionalDetails`.
 */
function retryNotice(turnId, message, additionalDetails, httpStatusCode) {
  return {
    method: 'error',
    params: {
      threadId: session.threadId,
      turnId,
      willRetry: true,
      error: {
        message,
        codexErrorInfo: { responseStreamDisconnected: { httpStatusCode } },
        additionalDetails,
        misalignment: null,
      },
    },
  };
}

/**
 * The retries before a retried error is final, over the default WebSocket
 * transport: release builds do not report the first WebSocket retry; after
 * five, Codex warns and falls back to HTTPS, which gets five of its own.
 */
function retryNotices(turnId, { additionalDetails, httpStatusCode }) {
  const notices = [];
  for (let n = 2; n <= STREAM_RETRIES; n++)
    notices.push(
      retryNotice(
        turnId,
        `Reconnecting... ${n}/${STREAM_RETRIES}`,
        additionalDetails,
        httpStatusCode
      )
    );
  notices.push({
    method: 'warning',
    params: {
      threadId: session.threadId,
      message: `Falling back from WebSockets to HTTPS transport. ${additionalDetails}`,
    },
  });
  for (let n = 1; n <= STREAM_RETRIES; n++)
    notices.push(
      retryNotice(
        turnId,
        `Reconnecting... ${n}/${STREAM_RETRIES}`,
        additionalDetails,
        httpStatusCode
      )
    );
  return notices;
}

/** Sends each notification 300ms apart, then calls `done`. */
function sendSpaced(notices, done) {
  const [first, ...rest] = notices;
  if (!first) return done();
  running.timer = setTimeout(() => {
    notify(first.method, first.params);
    sendSpaced(rest, done);
  }, 300);
}

function endTurn(turnId, status, error) {
  if (running?.timer) clearTimeout(running.timer);
  running = null;
  const threadId = session.threadId;
  notify('turn/completed', {
    threadId,
    turn: { id: turnId, items: [], status, error },
  });
  notify('thread/status/changed', { threadId, status: { type: 'idle' } });
}

/**
 * No network: five WebSocket retries failing to connect, the fallback to
 * HTTPS, then "waiting for network" for as long as the turn runs (every 5s
 * here; Codex waits 5s, doubling to 60s).
 */
function stayOffline(turnId) {
  const wsDetails = `stream disconnected before completion: ${CONNECTION_REFUSED}`;
  const waiting = () => {
    notify(
      'error',
      retryNotice(
        turnId,
        'Reconnecting... waiting for network',
        'Connection failed: error sending request',
        null
      ).params
    );
    running.timer = setTimeout(waiting, 5000);
  };
  sendSpaced(
    retryNotices(turnId, {
      additionalDetails: wsDetails,
      httpStatusCode: null,
    }).slice(0, -STREAM_RETRIES),
    waiting
  );
}

function failTurn(turnId, input) {
  const name = nextCase();
  const spec = CASES[name](session);
  process.stderr.write(`fake-codex-errors: failing this turn with ${name}\n`);
  const threadId = session.threadId;
  const userItem = {
    type: 'userMessage',
    id: randomUUID(),
    content: input ?? [],
  };
  notify('turn/started', {
    threadId,
    turn: { id: turnId, items: [], status: 'inProgress', error: null },
  });
  notify('thread/status/changed', {
    threadId,
    status: { type: 'active', activeFlags: [] },
  });
  notify('item/started', { threadId, turnId, item: userItem });
  notify('item/completed', { threadId, turnId, item: userItem });
  running = { turnId, timer: null };
  if (spec.offline) return stayOffline(turnId);
  const error = {
    message: spec.message,
    codexErrorInfo: spec.codexErrorInfo,
    additionalDetails: null,
    misalignment: null,
  };
  const notices = [
    ...(spec.retried ? retryNotices(turnId, spec.retried) : []),
    ...(spec.before ?? []),
    { method: 'error', params: { threadId, turnId, willRetry: false, error } },
  ];
  sendSpaced(notices, () => endTurn(turnId, 'failed', error));
}

function compact(threadId) {
  const turnId = `turn-${++turnSeq}`;
  notify('turn/started', {
    threadId,
    turn: { id: turnId, items: [], status: 'inProgress', error: null },
  });
  setTimeout(() => {
    notify('turn/completed', {
      threadId,
      turn: { id: turnId, items: [], status: 'completed', error: null },
    });
    notify('thread/status/changed', { threadId, status: { type: 'idle' } });
  }, 50);
}

function handleRequest(id, method, params) {
  switch (method) {
    case 'initialize':
      return respond(id, {
        userAgent: `codex_cli_rs/${VERSION} (fake-codex-errors)`,
        codexHome: fakeHome(),
        platformFamily: 'unix',
        platformOs: process.platform === 'darwin' ? 'macos' : process.platform,
      });
    case 'account/read':
      return respond(id, {
        account: {
          type: 'chatgpt',
          email: 'fake@example.com',
          planType: 'plus',
        },
        requiresOpenaiAuth: true,
      });
    case 'getAuthStatus':
      return respond(id, {
        authMethod: 'chatgpt',
        authToken: null,
        requiresOpenaiAuth: true,
      });
    case 'account/login/start':
      return respond(id, { type: 'apiKey' });
    case 'config/read':
      return respond(id, {
        config: {
          model: session.model,
          cli_auth_credentials_store: ephemeral ? 'ephemeral' : 'file',
        },
        origins: {},
      });
    case 'model/list':
      return respond(id, { data: MODELS.map(modelEntry), nextCursor: null });
    case 'thread/start': {
      const response = openThread(randomUUID(), params);
      respond(id, response);
      return notify('thread/started', { thread: response.thread });
    }
    case 'thread/resume':
      return respond(id, openThread(params.threadId ?? randomUUID(), params));
    case 'turn/start': {
      if (typeof params.model === 'string') session.model = params.model;
      const turnId = `turn-${++turnSeq}`;
      respond(id, {
        turn: { id: turnId, items: [], status: 'inProgress', error: null },
      });
      return failTurn(turnId, params.input);
    }
    case 'turn/steer':
      return refuse(id, -32600, 'no active turn to steer');
    case 'turn/interrupt':
      respond(id, {});
      if (running) endTurn(running.turnId, 'interrupted', null);
      return;
    case 'thread/compact/start':
      respond(id, {});
      return compact(params.threadId ?? session.threadId);
    case 'thread/inject_items':
      return respond(id, {});
    case 'thread/backgroundTerminals/list':
      return respond(id, { data: [], nextCursor: null });
    case 'thread/backgroundTerminals/terminate':
      return respond(id, {});
    default:
      // What Codex answers for a method it does not have.
      return refuse(id, -32600, `Invalid request: unknown variant \`${method}\``);
  }
}

const lines = createInterface({ input: process.stdin });
lines.on('line', (line) => {
  if (!line.trim()) return;
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    process.stderr.write(`fake-codex-errors: ignoring a line that is not JSON: ${line}\n`);
    return;
  }
  // Requests carry an id and a method; answers to our own requests (none are
  // sent) and notifications such as `initialized` need nothing back.
  if (message.id !== undefined && typeof message.method === 'string')
    handleRequest(message.id, message.method, message.params ?? {});
});
lines.on('close', () => process.exit(0));
