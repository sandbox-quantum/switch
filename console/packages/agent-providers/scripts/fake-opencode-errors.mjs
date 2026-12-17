#!/usr/bin/env node
// A stand-in for the `opencode` CLI (the 1.x line, driven through
// `opencode serve`) whose every chat turn fails, cycling through the errors
// below, so the failure messages can be seen in Console and in the room
// without a real model provider. Point Console at it by putting it on the PATH
// as `opencode` (a symlink named `opencode` in a directory ahead of the real one).
//
//   FAKE_OPENCODE_ERROR=<name>   always fail with that error
//   FAKE_OPENCODE_STATE=<file>   where the next index is kept (default: $TMPDIR/fake-opencode-errors.idx)
//
// `opencode --version` prints a 1.x version, so Console drives it through the
// HTTP server rather than `opencode acp`. The server answers the health check,
// lists one connected backend (which is what the sign-in check asks), opens
// sessions and takes prompts; each prompt then ends in a `session.error` on the
// event stream, shaped and worded as OpenCode 1.19 does (APIError,
// ContextOverflowError, ProviderAuthError, UnknownError); see CASES.

import { randomBytes } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const VERSION = '1.19.6';
const PROVIDER_ID = 'fake';
const MODEL_ID = 'fake-model';

function json(value) {
  return JSON.stringify(value);
}

// Each case is the `error` of the `session.error` event (and of the failed
// assistant message), shaped and worded as OpenCode 1.19 builds it. Sources
// are named per case; paths are in github.com/anomalyco/opencode at v1.19.6.
//
// How OpenCode words an APIError (packages/opencode/src/provider/error.ts,
// `message` and `parseAPICallError`): the AI SDK's provider packages read a
// JSON error body and use its `error.message` as the error's message
// (@ai-sdk/anthropic and @ai-sdk/openai: `errorToMessage: (data) =>
// data.error.message`); OpenCode keeps that verbatim. Only when the body
// could not be read (so the message is the bare HTTP status text) does it
// add the body, or its own words for an HTML page on 401 and 403.
// `statusCode`, `responseHeaders` and `responseBody` are the response's;
// `metadata.url` is the request URL. `isRetryable` is the AI SDK's: true for
// 408, 409, 429 and 5xx.
//
// `retry` is the `session.status` retry OpenCode sends before giving up
// (packages/opencode/src/session/retry.ts `retryable`, shown with the words
// it uses). OpenCode retries up to five times, waiting as long as the
// `retry-after` header says, so a real session.error after a retry comes
// much later than here; for an OpenCode Go limit it comes only after the
// limit resets.
//
// Most texts are OpenCode Zen's and Go's own (opencode.ai/zen/v1 and
// opencode.ai/zen/go/v1, the `opencode` providers): their server is in the
// same repository, packages/console/app/src/routes/zen/util/handler.ts, with
// the English wording in packages/console/app/src/i18n/en.ts. It answers
// every error as `{"type":"error","error":{"type":<class name>,"message"}}`.
// Where the text is a model vendor's, it is the vendor's documented one.

// A placeholder OpenCode Console workspace id: `wrk_` and a ULID
// (packages/console/core/src/identifier.ts).
const WORKSPACE = 'wrk_01J00000000000000000000000';
const ZEN_URL = 'https://opencode.ai/zen/v1/messages';
const GO_URL = 'https://opencode.ai/zen/go/v1/messages';
// What the Fetch standard gives a Response built from a string, as Zen's are.
const ZEN_HEADERS = { 'content-type': 'text/plain;charset=UTF-8' };

function zenError({ type, message, status, url = ZEN_URL, headers = {}, metadata }) {
  const body = { type: 'error', error: { type, message } };
  if (metadata !== undefined) body.metadata = metadata;
  return {
    name: 'APIError',
    data: {
      message,
      statusCode: status,
      // The AI SDK's default (@ai-sdk/provider APICallError).
      isRetryable: status === 408 || status === 409 || status === 429 || status >= 500,
      responseHeaders: { ...ZEN_HEADERS, ...headers },
      responseBody: json(body),
      metadata: { url },
    },
  };
}

const CASES = {
  // OpenCode Go's 5-hour limit: handler.ts throws GoUsageLimitError with
  // en.ts `zen.api.error.goSubscriptionRollingLimitExceeded`, `retryIn` from
  // handler.ts `formatRetryTime` (8100 s is "2hr 15min"), and answers it as a
  // 429 with `retry-after` and `metadata` {workspace, limitName}. retry.ts
  // words the retry itself (`It will reset in 2 hours 15 minutes`).
  go_usage_limit: () => {
    const link = `https://opencode.ai/workspace/${WORKSPACE}/go`;
    const retryMessage = `5 hour usage limit reached. It will reset in 2 hours 15 minutes. To continue using this model now, enable usage from your available balance`;
    return {
      retry: {
        message: `${retryMessage} - ${link}`,
        action: {
          reason: 'account_rate_limit',
          provider: 'opencode-go',
          title: 'Go limit reached',
          message: retryMessage,
          label: 'open settings',
          link,
        },
      },
      error: zenError({
        type: 'GoUsageLimitError',
        message: `5-hour usage limit reached. Resets in 2hr 15min. To continue using this model now, enable usage from your available balance: ${link}`,
        status: 429,
        url: GO_URL,
        headers: { 'retry-after': '8100' },
        metadata: { workspace: WORKSPACE, limitName: '5 hour' },
      }),
    };
  },
  // Zen's per-key limit: keyRateLimiter.ts throws RateLimitError with en.ts
  // `zen.api.error.rateLimitExceeded` and a 60 s retry-after.
  rate_limited: () => {
    const message = 'Rate limit exceeded. Please try again later.';
    return {
      retry: { message },
      error: zenError({
        type: 'RateLimitError',
        message,
        status: 429,
        headers: { 'retry-after': '60' },
        metadata: {},
      }),
    };
  },
  // Zen out of balance: handler.ts throws CreditsError with en.ts
  // `zen.api.error.insufficientBalance`, answered as a 401.
  out_of_quota: () => ({
    error: zenError({
      type: 'CreditsError',
      message: `Insufficient balance. Manage your billing here: https://opencode.ai/workspace/${WORKSPACE}/billing`,
      status: 401,
    }),
  }),
  // The workspace's own monthly cap: MonthlyLimitError with en.ts
  // `zen.api.error.workspaceMonthlyLimitReached`, a 401.
  spend_limit: () => ({
    error: zenError({
      type: 'MonthlyLimitError',
      message: `Your workspace has reached its monthly spending limit of $50. Manage your limits here: https://opencode.ai/workspace/${WORKSPACE}/billing`,
      status: 401,
    }),
  }),
  // A model Zen does not offer: ModelError with en.ts
  // `zen.api.error.modelNotSupported`, a 401.
  model_unavailable: () => ({
    error: zenError({
      type: 'ModelError',
      message: 'Model gpt-5-pro is not supported',
      status: 401,
    }),
  }),
  // A Zen key it does not know: AuthError with en.ts
  // `zen.api.error.invalidApiKey`, a 401.
  sign_in_rejected: () => ({
    error: zenError({ type: 'AuthError', message: 'Invalid API key.', status: 401 }),
  }),
  // No key at all for Anthropic: the AI SDK's LoadAPIKeyError
  // (@ai-sdk/provider-utils `loadApiKey`, called by @ai-sdk/anthropic with
  // description "Anthropic" and ANTHROPIC_API_KEY), which message-v2.ts
  // `fromError` turns into ProviderAuthError.
  provider_auth: () => ({
    error: {
      name: 'ProviderAuthError',
      data: {
        providerID: 'anthropic',
        message:
          "Anthropic API key is missing. Pass it using the 'apiKey' parameter or the ANTHROPIC_API_KEY environment variable.",
      },
    },
  }),
  // A 401 a gateway or proxy answered with an HTML page: the AI SDK could
  // not read the body, so the message was the status text and error.ts
  // `message` puts its own words in. The page is nginx's default 401 page.
  gateway_unauthorized: () => {
    const page =
      '<html>\r\n<head><title>401 Authorization Required</title></head>\r\n<body>\r\n<center><h1>401 Authorization Required</h1></center>\r\n<hr><center>nginx</center>\r\n</body>\r\n</html>\r\n';
    return {
      error: {
        name: 'APIError',
        data: {
          message:
            'Unauthorized: request was blocked by a gateway or proxy. Your authentication token may be missing or expired — try running `opencode auth login <your provider URL>` to re-authenticate.',
          statusCode: 401,
          isRetryable: false,
          responseHeaders: { 'content-type': 'text/html' },
          responseBody: page,
          metadata: { url: 'https://api.anthropic.com/v1/messages' },
        },
      },
    };
  },
  // Anthropic overloaded, as an HTTP 529 before the stream starts. The body
  // is Anthropic's documented overloaded_error ("Streaming messages", Error
  // events, and "Claude API errors": 529 overloaded_error). retry.ts says
  // "Provider is overloaded" while retrying.
  overloaded: () => ({
    retry: { message: 'Provider is overloaded' },
    error: {
      name: 'APIError',
      data: {
        message: 'Overloaded',
        statusCode: 529,
        isRetryable: true,
        responseHeaders: { 'content-type': 'application/json' },
        responseBody: json({
          type: 'error',
          error: { type: 'overloaded_error', message: 'Overloaded' },
        }),
        metadata: { url: 'https://api.anthropic.com/v1/messages' },
      },
    },
  }),
  // The same overloaded_error arriving mid-stream as an SSE `error` event.
  // @ai-sdk/anthropic passes the event's `error` object on as is; it is not
  // an Error and parseStreamError ignores it (its `type` is not "error"), so
  // fromError ends with UnknownError and the object as JSON.
  overloaded_mid_stream: () => {
    const message = json({ type: 'overloaded_error', message: 'Overloaded' });
    return {
      retry: { message },
      error: { name: 'UnknownError', data: { message } },
    };
  },
  // Anthropic's "prompt is too long" (400 invalid_request_error, "Context
  // windows" docs), in the full form OpenCode's own tests use
  // (packages/opencode/test/session/message-v2.test.ts). error.ts sees it
  // as an overflow (`isContextOverflow`), so it is a ContextOverflowError,
  // which keeps only message and body. With automatic compaction on (the
  // default) OpenCode sends this session.error and then compacts and goes on.
  too_large: () => ({
    error: {
      name: 'ContextOverflowError',
      data: {
        message: 'prompt is too long: 213462 tokens > 200000 maximum',
        responseBody: json({
          type: 'error',
          error: {
            type: 'invalid_request_error',
            message: 'prompt is too long: 213462 tokens > 200000 maximum',
          },
        }),
      },
    },
  }),
  // No connection to the provider: Bun's fetch fails with code
  // ConnectionRefused and the message below (in the opencode binary), which
  // @ai-sdk/provider-utils `handleFetchError` wraps as a retryable
  // APICallError "Cannot connect to API: …" with no status or body.
  network: () => {
    const message =
      'Cannot connect to API: Unable to connect. Is the computer able to access the url?';
    return {
      retry: { message },
      error: {
        name: 'APIError',
        data: {
          message,
          isRetryable: true,
          metadata: { url: 'https://api.anthropic.com/v1/messages' },
        },
      },
    };
  },
  // The connection dropped while the response was read: the error is Bun's
  // own, not wrapped by the AI SDK, and message-v2.ts `fromError` words it
  // "Connection reset by server", keeping code, syscall (empty when the error
  // has none) and Bun's message in `metadata`.
  network_reset: () => ({
    retry: { message: 'Connection reset by server' },
    error: {
      name: 'APIError',
      data: {
        message: 'Connection reset by server',
        isRetryable: true,
        metadata: {
          code: 'ECONNRESET',
          syscall: '',
          message:
            'The socket connection was closed unexpectedly. For more information, pass `verbose: true` in the second argument to fetch()',
        },
      },
    },
  }),
};
const ORDER = Object.keys(CASES);

if (process.env.FAKE_OPENCODE_ERROR && !(process.env.FAKE_OPENCODE_ERROR in CASES)) {
  process.stderr.write(
    `FAKE_OPENCODE_ERROR=${process.env.FAKE_OPENCODE_ERROR} is not one of: ${ORDER.join(', ')}\n`
  );
  process.exit(2);
}

const STATE_FILE = process.env.FAKE_OPENCODE_STATE || join(tmpdir(), 'fake-opencode-errors.idx');

function nextCase() {
  const forced = process.env.FAKE_OPENCODE_ERROR;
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

if (args[0] !== 'serve') {
  process.stderr.write(
    `fake-opencode-errors: only --version and serve are faked (got: ${args.join(' ')})\n`
  );
  process.exit(1);
}

function argValue(name) {
  for (let i = 0; i < args.length; i++) {
    if (args[i] === name) return args[i + 1];
    if (args[i].startsWith(`${name}=`)) return args[i].slice(name.length + 1);
  }
  return undefined;
}

const hostname = argValue('--hostname') ?? '127.0.0.1';
const port = Number.parseInt(argValue('--port') ?? '4096', 10);
const password = process.env.OPENCODE_SERVER_PASSWORD;
const expectedAuth = password
  ? `Basic ${Buffer.from(`opencode:${password}`).toString('base64')}`
  : null;
const cwd = process.cwd();

// OpenCode's ids: a prefix, then a time-ordered hex part and random base62.
let idCounter = 0;
function newId(prefix) {
  const time = (BigInt(Date.now()) * 0x1000n + BigInt(idCounter++ & 0xfff))
    .toString(16)
    .padStart(12, '0')
    .slice(-12);
  const alphabet = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz';
  const random = Array.from(randomBytes(14), (byte) => alphabet[byte % 62]).join('');
  return `${prefix}_${time}${random}`;
}

const sessions = new Map();
const streams = new Set();

function sessionInfo(id, directory) {
  const now = Date.now();
  return {
    id,
    slug: id.slice(-8).toLowerCase(),
    projectID: 'global',
    directory,
    title: 'Fake OpenCode session',
    version: VERSION,
    time: { created: now, updated: now },
  };
}

function ensureSession(id, directory = cwd) {
  let session = sessions.get(id);
  if (!session) {
    session = { info: sessionInfo(id, directory), busy: false };
    sessions.set(id, session);
  }
  return session;
}

function broadcast(type, properties) {
  const line = `data: ${json({ id: newId('evt'), type, properties })}\n\n`;
  for (const stream of streams) stream.write(line);
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function failTurn(session, body) {
  const sessionID = session.info.id;
  const model = {
    providerID: body?.model?.providerID ?? PROVIDER_ID,
    modelID: body?.model?.modelID ?? MODEL_ID,
  };
  const name = nextCase();
  const spec = CASES[name]();
  process.stderr.write(`fake-opencode-errors: failing this turn with ${name}\n`);

  session.busy = true;
  const userId = newId('msg');
  broadcast('message.updated', {
    info: {
      id: userId,
      sessionID,
      role: 'user',
      time: { created: Date.now() },
      agent: 'build',
      model,
    },
  });
  broadcast('session.status', { sessionID, status: { type: 'busy' } });
  await sleep(50);

  const assistant = {
    id: newId('msg'),
    sessionID,
    role: 'assistant',
    time: { created: Date.now() },
    parentID: userId,
    modelID: model.modelID,
    providerID: model.providerID,
    mode: 'build',
    agent: 'build',
    path: { cwd: session.info.directory, root: session.info.directory },
    cost: 0,
    tokens: { input: 0, output: 0, reasoning: 0, cache: { read: 0, write: 0 } },
  };
  broadcast('message.updated', { info: assistant });

  if (spec.retry) {
    broadcast('session.status', {
      sessionID,
      status: {
        type: 'retry',
        attempt: 1,
        message: spec.retry.message,
        ...(spec.retry.action ? { action: spec.retry.action } : {}),
        next: Date.now() + 200,
      },
    });
    await sleep(200);
    broadcast('session.status', { sessionID, status: { type: 'busy' } });
  }

  broadcast('message.updated', {
    info: { ...assistant, time: { ...assistant.time, completed: Date.now() }, error: spec.error },
  });
  broadcast('session.error', { sessionID, error: spec.error });
  session.busy = false;
  broadcast('session.status', { sessionID, status: { type: 'idle' } });
  broadcast('session.idle', { sessionID });
}

const PROVIDER = {
  id: PROVIDER_ID,
  name: 'Fake provider',
  source: 'config',
  env: [],
  options: {},
  models: {
    [MODEL_ID]: {
      id: MODEL_ID,
      providerID: PROVIDER_ID,
      name: 'Fake model',
      api: { id: MODEL_ID, url: 'https://192.0.2.10/v1', npm: '@ai-sdk/openai-compatible' },
      capabilities: {
        temperature: true,
        reasoning: false,
        attachment: false,
        toolcall: true,
        input: { text: true, audio: false, image: false, video: false, pdf: false },
        output: { text: true, audio: false, image: false, video: false, pdf: false },
        interleaved: false,
      },
      cost: { input: 0, output: 0, cache: { read: 0, write: 0 } },
      limit: { context: 200000, output: 32000 },
      status: 'active',
      options: {},
      headers: {},
      release_date: '2026-01-01',
      variants: {},
    },
  },
};

function send(res, status, body) {
  if (body === undefined) {
    res.writeHead(status);
    res.end();
    return;
  }
  const text = json(body);
  res.writeHead(status, {
    'content-type': 'application/json',
    'content-length': Buffer.byteLength(text),
  });
  res.end(text);
}

function notFound(res, what) {
  send(res, 404, { name: 'NotFoundError', data: { message: `${what} not found` } });
}

async function readBody(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const text = Buffer.concat(chunks).toString('utf8');
  if (!text) return undefined;
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

const server = createServer(async (req, res) => {
  if (expectedAuth && req.headers.authorization !== expectedAuth) {
    res.writeHead(401, { 'www-authenticate': 'Basic realm="opencode"' });
    res.end('Unauthorized');
    return;
  }
  const url = new URL(req.url ?? '/', `http://${hostname}`);
  const directory = url.searchParams.get('directory') ?? req.headers['x-opencode-directory'] ?? cwd;
  const parts = url.pathname.split('/').filter(Boolean).map(decodeURIComponent);
  const method = req.method ?? 'GET';
  const body = method === 'GET' ? undefined : await readBody(req);

  if (method === 'GET' && url.pathname === '/global/health')
    return send(res, 200, { healthy: true, version: VERSION });

  if (method === 'GET' && (url.pathname === '/event' || url.pathname === '/global/event')) {
    res.writeHead(200, {
      'content-type': 'text/event-stream',
      'cache-control': 'no-cache',
      connection: 'keep-alive',
    });
    res.write(`data: ${json({ id: newId('evt'), type: 'server.connected', properties: {} })}\n\n`);
    streams.add(res);
    const heartbeat = setInterval(() => {
      res.write(
        `data: ${json({ id: newId('evt'), type: 'server.heartbeat', properties: {} })}\n\n`
      );
    }, 10000);
    req.on('close', () => {
      clearInterval(heartbeat);
      streams.delete(res);
    });
    return;
  }

  if (method === 'GET' && url.pathname === '/provider')
    return send(res, 200, {
      all: [PROVIDER],
      default: { [PROVIDER_ID]: MODEL_ID },
      connected: [PROVIDER_ID],
    });
  if (method === 'GET' && url.pathname === '/provider/auth')
    return send(res, 200, { [PROVIDER_ID]: [{ type: 'api', label: 'API key' }] });
  if (method === 'GET' && url.pathname === '/config/providers')
    return send(res, 200, { providers: [PROVIDER], default: { [PROVIDER_ID]: MODEL_ID } });
  if (method === 'GET' && url.pathname === '/config') return send(res, 200, {});

  if (parts[0] === 'session') {
    if (parts.length === 1) {
      if (method === 'GET')
        return send(
          res,
          200,
          [...sessions.values()].map((s) => s.info)
        );
      if (method === 'POST') {
        const session = ensureSession(newId('ses'), String(directory));
        if (body?.permission) session.info.permission = body.permission;
        broadcast('session.created', { info: session.info });
        return send(res, 200, session.info);
      }
    }
    if (parts.length === 2 && parts[1] === 'status' && method === 'GET') {
      const status = {};
      for (const [id, session] of sessions) if (session.busy) status[id] = { type: 'busy' };
      return send(res, 200, status);
    }
    const id = parts[1];
    if (!id?.startsWith('ses')) return notFound(res, `Session ${id}`);
    // Any session id is taken as one this server already has, so a resumed
    // agent finds its conversation.
    const session = ensureSession(id, String(directory));
    if (parts.length === 2) {
      if (method === 'GET') return send(res, 200, session.info);
      if (method === 'PATCH') {
        if (body?.permission) session.info.permission = body.permission;
        if (typeof body?.title === 'string') session.info.title = body.title;
        session.info.time.updated = Date.now();
        broadcast('session.updated', { info: session.info });
        return send(res, 200, session.info);
      }
      if (method === 'DELETE') {
        sessions.delete(id);
        return send(res, 200, true);
      }
    }
    switch (`${method} ${parts[2]}`) {
      case 'POST prompt_async':
        send(res, 204);
        void failTurn(session, body);
        return;
      case 'POST message': {
        // The synchronous prompt: fail the same way, then answer with the failed message.
        await failTurn(session, body);
        return send(res, 200, {
          info: { id: newId('msg'), sessionID: id, role: 'assistant' },
          parts: [],
        });
      }
      case 'POST abort':
        session.busy = false;
        broadcast('session.status', { sessionID: id, status: { type: 'idle' } });
        return send(res, 200, true);
      case 'GET message':
        return send(res, 200, []);
      case 'GET children':
      case 'GET todo':
      case 'GET diff':
        return send(res, 200, []);
      case 'POST summarize':
        return send(res, 200, true);
      default:
        return notFound(res, `${method} ${url.pathname}`);
    }
  }

  if (
    (parts[0] === 'permission' || parts[0] === 'question') &&
    method === 'POST' &&
    parts.length === 3
  )
    return send(res, 200, true);
  if ((parts[0] === 'permission' || parts[0] === 'question') && method === 'GET')
    return send(res, 200, []);

  return notFound(res, `${method} ${url.pathname}`);
});

server.on('error', (error) => {
  process.stderr.write(`fake-opencode-errors: ${error.message}\n`);
  process.exit(1);
});

server.listen(port, hostname, () => {
  const address = server.address();
  const actual = typeof address === 'object' && address ? address.port : port;
  process.stdout.write(`opencode server listening on http://${hostname}:${actual}\n`);
});

function shutdown() {
  for (const stream of streams) stream.end();
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 500).unref();
}
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
