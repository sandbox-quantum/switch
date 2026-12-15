#!/usr/bin/env node
// A stand-in for Google's Antigravity CLI (`agy`) whose every chat turn fails,
// cycling through the errors below, so the failure messages can be seen in
// Console and in the room without a real provider. Point Console at it by
// putting it on the PATH as `agy` (a symlink named `agy` in a directory on the
// PATH; Console looks for `agy` before a legacy `antigravity-acp`).
//
//   FAKE_ANTIGRAVITY_ERROR=<name>   always fail with that error
//   FAKE_ANTIGRAVITY_STATE=<file>   where the next index is kept (default: $TMPDIR/fake-antigravity-errors.idx)
//
// `agy --version`, `agy acp --login` and `agy update` answer as a working CLI
// would. `agy acp` serves ACP over stdin/stdout as a signed-in agy: the
// sign-in check (`initialize`, then `session/list`) passes, sessions start,
// and every `session/prompt` fails with the next error.
//
// Every wording and shape below was read out of agy 1.5.30 (macOS arm64)
// itself, not guessed. agy does not answer a failed turn with a JSON-RPC
// error: its ACP server (cli/acp/server, sendStepUpdatesForGen) turns the
// turn's error step into an `agent_message_chunk` whose text is
// fmt.Sprintf("\n⚠ %s\n", steps.ErrorMessage(step)), and then answers the
// `session/prompt` with `stopReason: "end_turn"` (awaitTurnRelease). The
// text is the step's user-facing message (cortex utils), falling back to the
// short error when that message is empty or the generic one. When agy has a
// short error that the high-traffic message does not already contain, it
// appends it as " (<short error>)"; that part is Google's server text, so it
// is left out here. A JSON-RPC error answers a prompt only before the turn
// starts, such as `-32000 Authentication required` from requireAuth.

import { randomUUID } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';

const VERSION = '1.5.999';
const MODELS = [
  { modelId: 'gemini-3-pro', name: 'Gemini 3 Pro' },
  { modelId: 'gemini-3-flash', name: 'Gemini 3 Flash' },
];
const MODES = [
  { id: 'default', name: 'Default' },
  { id: 'accept-edits', name: 'Accept edits' },
  { id: 'auto', name: 'Auto' },
  { id: 'plan', name: 'Plan' },
];

// Each case is how agy reports one failure: `step` is the text of the error
// step it shows in the chat, `rpc` a JSON-RPC error refusing the prompt. The
// comment above each names where in agy the text comes from.
const CASES = {
  // utils.CustomUserErrorMessageFromHTTPError, for ErrorInfo reason QUOTA_EXHAUSTED.
  out_of_quota: { step: 'You have exhausted your quota on this model.' },
  // The same function, for reasons RATE_LIMIT_EXCEEDED and MODEL_CAPACITY_EXHAUSTED:
  // agy's wording for both a rate limit and a model out of capacity (503).
  high_traffic: {
    step: 'Our servers are experiencing high traffic right now, please try again in a minute.',
  },
  // The same function, for reason INSUFFICIENT_G1_CREDITS_BALANCE.
  ai_credits_low: { step: 'Your AI credits balance is too low to continue.' },
  // The same function, for reason PREPAID_BALANCE_EXHAUSTED.
  prepaid_credits_empty: {
    step: 'Your organization is out of prepaid AI credits. Contact your administrator to add more credits.',
  },
  // The same function, for reason VALIDATION_REQUIRED.
  verification_required: { step: 'Verification Required' },
  // utils.getUserFriendlyErrorMessage, for a 403 or 404 whose error says
  // "publisher model" and "does not have access".
  model_unavailable: {
    step: 'The requested model was not found, or your project does not have access to it.',
  },
  // utils.GeneratorErrorToDetails, with error code 16 (UNAUTHENTICATED).
  sign_in_expired: { step: 'Authentication expired. Please log back in.' },
  // utils.CustomUserErrorMessageFromHTTPError and getUserFriendlyErrorMessage,
  // when neterr.IsNetworkError (a refused connection, say).
  network: {
    step: 'There was a network issue connecting to the server, please try again.',
  },
  // server.requireAuth, which handleSessionPrompt calls before anything else.
  sign_in_required: {
    rpc: { code: -32000, message: 'Authentication required' },
  },
  // The generic message, shown when the error step carries no other text
  // (steps.ErrorMessage, utils.getUserFriendlyErrorMessage): the unknown case.
  unknown: { step: 'Agent execution terminated due to error.' },
};
const ORDER = Object.keys(CASES);

if (process.env.FAKE_ANTIGRAVITY_ERROR && !(process.env.FAKE_ANTIGRAVITY_ERROR in CASES)) {
  process.stderr.write(
    `FAKE_ANTIGRAVITY_ERROR=${process.env.FAKE_ANTIGRAVITY_ERROR} is not one of: ${ORDER.join(', ')}\n`
  );
  process.exit(2);
}

const STATE_FILE =
  process.env.FAKE_ANTIGRAVITY_STATE || join(tmpdir(), 'fake-antigravity-errors.idx');

function nextCase() {
  const forced = process.env.FAKE_ANTIGRAVITY_ERROR;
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
  process.stdout.write(`agy ${VERSION}\n`);
  process.exit(0);
}

if (args[0] === 'update') {
  process.stdout.write(`agy ${VERSION} is already the latest version.\n`);
  process.exit(0);
}

if (args[0] === 'acp' && args.includes('--login')) {
  process.stdout.write('Already signed in to Antigravity as fake@example.com.\n');
  process.exit(0);
}

if (args[0] !== 'acp') {
  process.stderr.write(
    `fake-antigravity-errors: only --version, update, acp --login and the acp server are faked (got: ${args.join(' ')})\n`
  );
  process.exit(1);
}

// The ACP server `agy acp` runs: JSON-RPC 2.0, one message per line.

function write(message) {
  process.stdout.write(`${JSON.stringify({ jsonrpc: '2.0', ...message })}\n`);
}

function reply(id, result) {
  write({ id, result });
}

const sessions = new Map();
/** Prompts not yet answered, by request id, so `session/cancel` can end them. */
const pending = new Map();

function sessionResult(sessionId) {
  const session = sessions.get(sessionId) ?? {
    modelId: MODELS[0].modelId,
    modeId: 'default',
  };
  sessions.set(sessionId, session);
  return {
    sessionId,
    models: { availableModels: MODELS, currentModelId: session.modelId },
    modes: { availableModes: MODES, currentModeId: session.modeId },
  };
}

/** The step index agy keys a message chunk's `messageId` with (`step-<n>`). */
let stepIndex = 0;

function failPrompt(id, sessionId) {
  const name = nextCase();
  const failure = CASES[name];
  process.stderr.write(`fake-antigravity-errors: failing this turn with ${name}\n`);
  if (failure.rpc) {
    write({ id, error: failure.rpc });
    return;
  }
  write({
    method: 'session/update',
    params: {
      sessionId,
      update: {
        sessionUpdate: 'agent_thought_chunk',
        content: { type: 'text', text: 'Thinking…' },
      },
    },
  });
  const timer = setTimeout(() => {
    pending.delete(id);
    stepIndex += 1;
    write({
      method: 'session/update',
      params: {
        sessionId,
        update: {
          sessionUpdate: 'agent_message_chunk',
          content: { type: 'text', text: `\n⚠ ${failure.step}\n` },
          messageId: `step-${stepIndex}`,
        },
      },
    });
    reply(id, { stopReason: 'end_turn' });
  }, 300);
  pending.set(id, { sessionId, timer });
}

function handleRequest(message) {
  const { id, method, params = {} } = message;
  switch (method) {
    case 'initialize':
      reply(id, {
        protocolVersion: 1,
        agentInfo: { name: 'agy', version: VERSION },
        agentCapabilities: {
          loadSession: false,
          promptCapabilities: {
            image: true,
            audio: true,
            embeddedContext: true,
          },
          mcpCapabilities: { http: true, sse: false },
          sessionCapabilities: { resume: {} },
        },
        authMethods: [
          { id: 'oauth-personal', name: 'Sign in with Google' },
          { id: 'gemini-api-key', name: 'Use a Gemini API key' },
        ],
      });
      return;
    case 'authenticate':
      reply(id, {});
      return;
    case 'session/list':
      reply(id, {
        sessions: [...sessions.keys()].map((sessionId) => ({
          sessionId,
          cwd: process.cwd(),
        })),
      });
      return;
    case 'session/new':
      reply(id, sessionResult(randomUUID()));
      return;
    case 'session/load':
    case 'session/resume':
      reply(id, sessionResult(params.sessionId ?? randomUUID()));
      return;
    case 'session/set_mode':
      sessionResult(params.sessionId);
      sessions.get(params.sessionId).modeId = params.modeId;
      reply(id, {});
      return;
    case 'session/set_model':
      sessionResult(params.sessionId);
      sessions.get(params.sessionId).modelId = params.modelId;
      reply(id, {});
      return;
    case 'session/prompt':
      failPrompt(id, params.sessionId);
      return;
    default:
      reply(id, {});
  }
}

function handleNotification(message) {
  if (message.method !== 'session/cancel') return;
  for (const [id, prompt] of pending)
    if (prompt.sessionId === message.params?.sessionId) {
      clearTimeout(prompt.timer);
      pending.delete(id);
      reply(id, { stopReason: 'cancelled' });
    }
}

const lines = createInterface({ input: process.stdin });
lines.on('line', (line) => {
  if (!line.trim()) return;
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    process.stderr.write(`fake-antigravity-errors: ignoring a line that is not JSON: ${line}\n`);
    return;
  }
  if (message.method === undefined) return; // an answer to a request of ours; none are sent
  if (message.id !== undefined) handleRequest(message);
  else handleNotification(message);
});
// Once stdin closes the process exits by itself, after answering any prompt still pending.
