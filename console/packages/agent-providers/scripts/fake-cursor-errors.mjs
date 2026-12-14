#!/usr/bin/env node
// A stand-in for Cursor's CLI (`agent`) whose every chat turn fails, cycling
// through the errors below, so the failure messages can be seen in Console and
// in the room without a real provider. Point Console at it by putting it on
// the PATH as `agent` (a symlink named `agent` in a directory ahead of the real
// one; `cursor-agent` works too, and is looked for second).
//
//   FAKE_CURSOR_ERROR=<name>   always fail with that error
//   FAKE_CURSOR_STATE=<file>   where the next index is kept (default: $TMPDIR/fake-cursor-errors.idx)
//   FAKE_CURSOR_SHAPE=<shape>  how a failure reaches Console (default: reply)
//
// The shapes:
//
//   reply        What Cursor's CLI (2026.11) does: it catches the failure
//                inside its prompt handler, writes it into the reply as an
//                agent_message_chunk ("Upgrade your plan to continue" for a
//                usage or rate limit, "Error: <class>: <message>" otherwise)
//                and answers session/prompt with stopReason end_turn, so the
//                turn completes.
//   rpc          What the ACP SDK sends for an error the agent lets escape the
//                prompt handler: code -32603, message "Internal error", the
//                error's message in data.details (or its JSON, parsed, as data).
//   rpc-message  A JSON-RPC error carrying the provider's message as its own
//                message. Cursor does not send this; it shows what Console
//                makes of the error text when it reaches the turn's message.
//
// `agent --version` and `agent about` answer as a working, signed-in Cursor
// CLI would, and `agent acp` speaks the ACP the session host uses.

import { randomUUID } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';

const VERSION = '2026.11.05-fake000';
const MODELS = [
  { modelId: 'auto', name: 'Auto' },
  { modelId: 'composer-1', name: 'Composer 1' },
  { modelId: 'gpt-5.3-codex', name: 'GPT-5.3 Codex' },
  { modelId: 'sonnet-4.5', name: 'Claude 4.5 Sonnet' },
];

// What the CLI writes into the reply for an error that needs the user to act,
// by the action Cursor's servers attach to it.
const ACTION_TEXT = {
  login: 'Please sign in to continue',
  upgrade: 'Upgrade your plan to continue',
  payment: 'Add a payment method to continue',
  config: 'Check your settings to continue',
};

// Each case: the error the CLI's agent client throws. `className` is the class
// it classifies a server error into (`ActionRequiredError` carries an
// `action`), `code` the server's error code behind it, and `message` the
// error's message: the server's title and detail joined by a space. The
// wording of titles and details comes from Cursor's servers, not the CLI, so
// it is a likeness, not a copy.
const CASES = {
  rate_limited: {
    code: 'ERROR_RATE_LIMITED',
    className: 'ActionRequiredError',
    action: 'upgrade',
    message:
      "Rate limit exceeded You've sent too many requests in a short time. Please wait a moment and try again.",
  },
  usage_limit: {
    code: 'ERROR_PRO_USER_USAGE_LIMIT',
    className: 'ActionRequiredError',
    action: 'upgrade',
    message:
      'Usage limit reached You have used all of the included usage on your plan for this billing cycle. Upgrade your plan or wait for it to reset.',
  },
  out_of_quota: {
    code: 'ERROR_USAGE_PRICING_REQUIRED',
    className: 'ActionRequiredError',
    action: 'payment',
    message:
      'Out of credits Your team is out of credits for usage-based pricing. Add a payment method or raise the spend limit to continue.',
  },
  model_unavailable: {
    code: 'ERROR_CUSTOM_MESSAGE',
    className: 'NonRetriableError',
    message:
      'Model unavailable Your plan does not have access to model gpt-5.3-codex-high. Pick another model or ask your team admin to enable it.',
  },
  sign_in_rejected: {
    code: 'ERROR_AUTH_TOKEN_EXPIRED',
    className: 'ActionRequiredError',
    action: 'login',
    message:
      "Authentication error Your session token has expired. Run 'agent login' to sign in again.",
  },
  overloaded: {
    code: 'ERROR_CUSTOM_MESSAGE',
    className: 'RetriableError',
    message:
      'Provider overloaded The model provider is overloaded right now. Please try again in a few minutes.',
  },
  too_large: {
    code: 'ERROR_CUSTOM_MESSAGE',
    className: 'NonRetriableError',
    message:
      "Conversation too long This conversation no longer fits in the model's context window. Start a new chat to continue.",
  },
  network: {
    code: null,
    className: 'RetriableError',
    message: '[unavailable] connect ECONNREFUSED 192.0.2.20:443',
  },
  inexact: {
    code: 'ERROR_CUSTOM_MESSAGE',
    className: 'NonRetriableError',
    message: JSON.stringify({
      type: 'error',
      error: {
        type: 'rate_limit_error',
        message: 'Number of request tokens has exceeded your per-minute rate limit',
      },
      request_id: 'req_1',
      retry_after_ms: 30000,
    }),
  },
  unknown: {
    code: null,
    className: 'NonRetriableError',
    message: "Tool runner crashed: undefined is not a function (reading 'map')",
  },
};
const ORDER = Object.keys(CASES);
const SHAPES = ['reply', 'rpc', 'rpc-message'];

if (process.env.FAKE_CURSOR_ERROR && !(process.env.FAKE_CURSOR_ERROR in CASES)) {
  process.stderr.write(
    `FAKE_CURSOR_ERROR=${process.env.FAKE_CURSOR_ERROR} is not one of: ${ORDER.join(', ')}\n`
  );
  process.exit(2);
}
const SHAPE = process.env.FAKE_CURSOR_SHAPE || 'reply';
if (!SHAPES.includes(SHAPE)) {
  process.stderr.write(`FAKE_CURSOR_SHAPE=${SHAPE} is not one of: ${SHAPES.join(', ')}\n`);
  process.exit(2);
}

const STATE_FILE = process.env.FAKE_CURSOR_STATE || join(tmpdir(), 'fake-cursor-errors.idx');

function nextCase() {
  const forced = process.env.FAKE_CURSOR_ERROR;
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

if (args.includes('--version') || args.includes('-v')) {
  process.stdout.write(`${VERSION}\n`);
  process.exit(0);
}

if (args[0] === 'about') {
  process.stdout.write(
    [
      'About Cursor CLI',
      '',
      `CLI Version         ${VERSION}`,
      'Model               Auto',
      `OS                  ${process.platform} (${process.arch})`,
      'Terminal            unknown',
      'Shell               unknown',
      'User Email          fake@example.com',
      '',
    ].join('\n')
  );
  process.exit(0);
}

if (args[0] === 'status') {
  process.stdout.write('\n ✓ Logged in as fake@example.com\n\n');
  process.exit(0);
}

if (args[0] !== 'acp') {
  process.stderr.write(
    `fake-cursor-errors: only --version, about, status and acp are faked (got: ${args.join(' ')})\n`
  );
  process.exit(1);
}

// The Agent Client Protocol, newline-delimited JSON-RPC over stdin/stdout.

function write(message) {
  process.stdout.write(`${JSON.stringify({ jsonrpc: '2.0', ...message })}\n`);
}
function result(id, value) {
  write({ id, result: value });
}
function notify(method, params) {
  write({ method, params });
}

const sessions = new Set();

function sessionAnswer(sessionId) {
  sessions.add(sessionId);
  return {
    sessionId,
    modes: {
      currentModeId: 'agent',
      availableModes: [
        { id: 'agent', name: 'Agent', description: 'Full agent capabilities with tool access' },
        {
          id: 'plan',
          name: 'Plan',
          description: 'Read-only mode for planning and designing before implementation',
        },
        { id: 'ask', name: 'Ask', description: 'Q&A mode - no edits or command execution' },
      ],
    },
    // A models list rather than a `model` select, so any model an agent was
    // saved with is taken by session/set_model.
    models: { currentModelId: 'auto', availableModels: MODELS },
  };
}

/** What the CLI's prompt handler writes into the reply for `spec`. */
function replyText(spec) {
  if (spec.className === 'ActionRequiredError') return `\n\n${ACTION_TEXT[spec.action]}`;
  return `\n\nError: ${spec.className}: ${spec.message}`;
}

/** The ACP SDK's answer to an error thrown from a request handler. */
function sdkInternalError(message) {
  let data;
  try {
    data = JSON.parse(message);
  } catch {
    data = { details: message };
  }
  return { code: -32603, message: 'Internal error', data };
}

function failPrompt(id, params) {
  const name = nextCase();
  const spec = CASES[name];
  process.stderr.write(`fake-cursor-errors: failing this turn with ${name} (${SHAPE})\n`);
  if (SHAPE === 'reply') {
    notify('session/update', {
      sessionId: params.sessionId,
      update: {
        sessionUpdate: 'agent_message_chunk',
        content: { type: 'text', text: replyText(spec) },
      },
    });
    result(id, { stopReason: 'end_turn' });
    return;
  }
  if (SHAPE === 'rpc') {
    write({ id, error: sdkInternalError(spec.message) });
    return;
  }
  write({ id, error: { code: -32603, message: spec.message, data: { details: spec.message } } });
}

function handleRequest(message) {
  const { id, method, params = {} } = message;
  switch (method) {
    case 'initialize':
      result(id, {
        protocolVersion: 1,
        agentCapabilities: {
          loadSession: true,
          mcpCapabilities: { http: true, sse: true },
          promptCapabilities: { audio: false, embeddedContext: false, image: true },
          sessionCapabilities: { list: {} },
        },
        authMethods: [
          {
            id: 'cursor_login',
            name: 'Cursor Login',
            description:
              "Authenticate using existing Cursor login credentials. Run 'agent login' first if not logged in.",
          },
        ],
      });
      return;
    case 'authenticate':
      result(id, {});
      return;
    case 'session/new':
      result(id, sessionAnswer(randomUUID()));
      return;
    case 'session/load':
      result(id, sessionAnswer(params.sessionId ?? randomUUID()));
      return;
    case 'session/prompt':
      failPrompt(id, params);
      return;
    case 'session/set_mode':
      notify('session/update', {
        sessionId: params.sessionId,
        update: { sessionUpdate: 'current_mode_update', currentModeId: params.modeId },
      });
      result(id, {});
      return;
    default:
      // session/set_model, session/set_config_option, session/list and the rest.
      result(id, {});
  }
}

const lines = createInterface({ input: process.stdin });
lines.on('line', (line) => {
  if (!line.trim()) return;
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    process.stderr.write(`fake-cursor-errors: ignoring a line that is not JSON: ${line}\n`);
    return;
  }
  // Answers to requests of ours (none are sent) and notifications such as
  // session/cancel need no reply.
  if (message.method && message.id !== undefined) handleRequest(message);
});
lines.on('close', () => process.exit(0));
