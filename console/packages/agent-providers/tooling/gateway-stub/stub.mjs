#!/usr/bin/env node
import { randomUUID } from 'node:crypto';
// A recording stub of the Switch Cloud provider gateway, for checking which
// routes each pinned agent CLI calls for a model provider (the "Verified
// matrix" of the cloud-model-providers change) and, in the scheduled
// conformance lane, that a pin bump still calls the routes the gateway allows.
//
//   STUB_LOG=/out/run.jsonl node stub.mjs
//
// Every request is appended to STUB_LOG as one JSON line: method, path, query
// (names; values only for the few that select a wire format), header names
// (never values), the body's top-level keys, model and stream flag, and where
// the fake key was sent (`keyIn`). A fake key is any value holding
// STUB_KEY_MARKER, so give the CLI keys such as `stubkey-anthropic`. Nothing
// else from a header, body or query value is written.
//
// It answers each API shape with a minimal valid reply ("pong"), so the CLI
// gets as far as it can: OpenAI chat completions and responses (JSON and SSE),
// Anthropic messages (JSON and SSE, also as Vertex rawPredict), Gemini
// generateContent and streamGenerateContent (JSON array and `alt=sse`, also on
// Vertex), Bedrock Converse, ConverseStream, InvokeModel and
// InvokeModelWithResponseStream (AWS event stream), and every model listing.
// A CONNECT or absolute-URI request (a CLI using it as an HTTP proxy) is
// recorded with its target host and refused, which shows a host a CLI insists
// on when HTTPS_PROXY points here.
//
// Forwarding (a real turn): with STUB_FORWARD_ORIGIN (an https origin) and
// STUB_FORWARD_KEY_FILE, a request whose path (after any `/t/<token>` prefix)
// starts with STUB_FORWARD_PREFIX (default `/model/`) is sent on to that
// origin with the key from the file as `Authorization: Bearer`, the request's
// own credentials dropped, and the reply piped back unchanged. The key is
// read from the file only, and never logged.
//
// STUB_REFUSE (a regular expression on the path) answers matching routes with
// a 403, as the gateway does for a route off its allow-list, to check that a
// CLI carries on without one (Claude Code's Bedrock model-profile listing).
import { appendFileSync, readFileSync } from 'node:fs';
import { createServer, request as httpRequest } from 'node:http';
import { request as httpsRequest } from 'node:https';
import { posix } from 'node:path';
import { crc32 } from 'node:zlib';

const PORT = Number(process.env.STUB_PORT ?? 8080);
const HOST = process.env.STUB_HOST ?? '127.0.0.1';
const LOG = process.env.STUB_LOG ?? '';
const MARKER = process.env.STUB_KEY_MARKER ?? 'stubkey';
const REPLY = process.env.STUB_REPLY ?? 'pong';
const MODELS = (
  process.env.STUB_MODELS ??
  'stub-model,claude-sonnet-5,gpt-5,gemini-2.5-pro,grok-4,llama-3.3-70b-versatile,anthropic/claude-sonnet-5,eu.anthropic.claude-sonnet-5'
)
  .split(',')
  .filter(Boolean);
const FORWARD_ORIGIN = process.env.STUB_FORWARD_ORIGIN ?? '';
const FORWARD_PREFIX = process.env.STUB_FORWARD_PREFIX ?? '/model/';
/** Routes refused with a 403, as the gateway refuses a route off its allow-list: a regular expression. */
const REFUSE = process.env.STUB_REFUSE ? new RegExp(process.env.STUB_REFUSE) : null;
const FORWARD_KEY_FILE = process.env.STUB_FORWARD_KEY_FILE ?? '';
/** Query parameters whose values say which wire format is wanted, not who is calling. */
const QUERY_VALUES = new Set(['alt', 'beta', 'api-version', 'pageSize', 'limit']);
/** Request headers never forwarded: the CLI's own credentials and hop-by-hop headers. */
const DROPPED = new Set([
  'authorization',
  'x-api-key',
  'x-goog-api-key',
  'host',
  'connection',
  'content-length',
  'proxy-authorization',
  'x-amz-security-token',
  'x-amz-date',
  'x-amz-content-sha256',
]);

const forwardKey = FORWARD_KEY_FILE ? readFileSync(FORWARD_KEY_FILE, 'utf8').trim() : '';
if (FORWARD_ORIGIN && !forwardKey) throw new Error('STUB_FORWARD_KEY_FILE is empty or unset.');

function record(entry) {
  const line = JSON.stringify({ t: new Date().toISOString(), ...entry });
  if (LOG) appendFileSync(LOG, `${line}\n`);
  process.stdout.write(`${line}\n`);
}

/** Where the fake key went: header names (with the scheme for Authorization), the path, or query names. */
function keyPlaces(req, url) {
  const places = [];
  for (const [name, value] of Object.entries(req.headers)) {
    const text = Array.isArray(value) ? value.join(',') : String(value ?? '');
    if (!text.includes(MARKER)) continue;
    const scheme = /^(\w+)\s/.exec(text)?.[1];
    places.push(scheme ? `${name}: ${scheme}` : name);
  }
  if (url.pathname.includes(MARKER)) places.push('path');
  for (const [name, value] of url.searchParams)
    if (value.includes(MARKER)) places.push(`query:${name}`);
  return places;
}

function queryOf(url) {
  const query = {};
  for (const [name, value] of url.searchParams) query[name] = QUERY_VALUES.has(name) ? value : '…';
  return query;
}

function bodyFacts(body) {
  if (!body.length) return {};
  try {
    const parsed = JSON.parse(body.toString('utf8'));
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return { body: 'json' };
    const facts = { bodyKeys: Object.keys(parsed).sort() };
    if (typeof parsed.model === 'string') facts.model = parsed.model;
    if (typeof parsed.stream === 'boolean') facts.stream = parsed.stream;
    return facts;
  } catch {
    return { body: `${body.length} bytes, not JSON` };
  }
}

/** The path with a gateway token prefix (`/t/<token>`) taken off, as the gateway does. */
function routePath(pathname) {
  return pathname.replace(/^\/(?:t|%74)\/[^/]+/, '') || '/';
}

function isSafePath(rawUrl, path) {
  if (rawUrl.includes('#')) return false;
  const rawPath = rawUrl.split('?')[0];
  if (!rawPath.startsWith('/') || rawPath.startsWith('//') || path.startsWith('//')) return false;
  if (rawPath.includes('\\') || /%2e|%2f|%5c|%25|%00/i.test(rawPath)) return false;
  try {
    const decodedRaw = decodeURIComponent(rawPath);
    const decodedPath = decodeURIComponent(path);
    if (decodedRaw.includes('\\') || decodedPath.includes('\\')) return false;
    if (
      decodedRaw.split('/').some((part) => part === '.' || part === '..') ||
      decodedPath.split('/').some((part) => part === '.' || part === '..')
    )
      return false;
    return (
      posix.normalize(decodedRaw) === decodedRaw && posix.normalize(decodedPath) === decodedPath
    );
  } catch {
    return false;
  }
}

// ---- replies -------------------------------------------------------------

const json = (res, status, value) => {
  res.writeHead(status, { 'content-type': 'application/json' });
  res.end(JSON.stringify(value));
};

function sse(res, events) {
  res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' });
  for (const [event, data] of events)
    res.write(
      `${event ? `event: ${event}\n` : ''}data: ${typeof data === 'string' ? data : JSON.stringify(data)}\n\n`
    );
  res.end();
}

function modelList() {
  const created = Math.floor(Date.now() / 1000);
  // One body that reads as an OpenAI, Anthropic and Gemini model list at once.
  return {
    object: 'list',
    data: MODELS.map((id) => ({
      id,
      object: 'model',
      type: 'model',
      created,
      created_at: new Date().toISOString(),
      owned_by: 'stub',
      display_name: id,
      name: id,
      context_length: 200000,
      pricing: { prompt: '0', completion: '0' },
    })),
    has_more: false,
    first_id: MODELS[0],
    last_id: MODELS.at(-1),
    models: MODELS.map((id) => ({
      name: `models/${id}`,
      baseModelId: id,
      displayName: id,
      inputTokenLimit: 200000,
      outputTokenLimit: 8192,
      supportedGenerationMethods: ['generateContent', 'streamGenerateContent', 'countTokens'],
    })),
  };
}

function anthropicMessage(model) {
  return {
    id: `msg_${randomUUID()}`,
    type: 'message',
    role: 'assistant',
    model,
    content: [{ type: 'text', text: REPLY }],
    stop_reason: 'end_turn',
    stop_sequence: null,
    usage: { input_tokens: 5, output_tokens: 1 },
  };
}

function anthropicEvents(model) {
  const message = { ...anthropicMessage(model), content: [], stop_reason: null };
  return [
    ['message_start', { type: 'message_start', message }],
    [
      'content_block_start',
      { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } },
    ],
    ['ping', { type: 'ping' }],
    [
      'content_block_delta',
      { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: REPLY } },
    ],
    ['content_block_stop', { type: 'content_block_stop', index: 0 }],
    [
      'message_delta',
      {
        type: 'message_delta',
        delta: { stop_reason: 'end_turn', stop_sequence: null },
        usage: { output_tokens: 1 },
      },
    ],
    ['message_stop', { type: 'message_stop' }],
  ];
}

function chatCompletion(model) {
  return {
    id: `chatcmpl-${randomUUID()}`,
    object: 'chat.completion',
    created: Math.floor(Date.now() / 1000),
    model,
    choices: [
      {
        index: 0,
        message: { role: 'assistant', content: REPLY },
        finish_reason: 'stop',
        logprobs: null,
      },
    ],
    usage: { prompt_tokens: 5, completion_tokens: 1, total_tokens: 6 },
  };
}

function chatEvents(model) {
  const base = {
    id: `chatcmpl-${randomUUID()}`,
    object: 'chat.completion.chunk',
    created: Math.floor(Date.now() / 1000),
    model,
  };
  return [
    [
      null,
      {
        ...base,
        choices: [{ index: 0, delta: { role: 'assistant', content: '' }, finish_reason: null }],
      },
    ],
    [null, { ...base, choices: [{ index: 0, delta: { content: REPLY }, finish_reason: null }] }],
    [null, { ...base, choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] }],
    [
      null,
      { ...base, choices: [], usage: { prompt_tokens: 5, completion_tokens: 1, total_tokens: 6 } },
    ],
    [null, '[DONE]'],
  ];
}

function response(model, status, withOutput) {
  const item = {
    type: 'message',
    id: `msg_${randomUUID()}`,
    status: 'completed',
    role: 'assistant',
    content: [{ type: 'output_text', text: REPLY, annotations: [] }],
  };
  return {
    id: `resp_${randomUUID()}`,
    object: 'response',
    created_at: Math.floor(Date.now() / 1000),
    status,
    model,
    output: withOutput ? [item] : [],
    usage: withOutput
      ? {
          input_tokens: 5,
          output_tokens: 1,
          total_tokens: 6,
          input_tokens_details: { cached_tokens: 0 },
          output_tokens_details: { reasoning_tokens: 0 },
        }
      : null,
  };
}

function responseEvents(model) {
  const done = response(model, 'completed', true);
  const item = done.output[0];
  const part = item.content[0];
  const events = [
    { type: 'response.created', response: response(model, 'in_progress', false) },
    { type: 'response.in_progress', response: response(model, 'in_progress', false) },
    {
      type: 'response.output_item.added',
      output_index: 0,
      item: { ...item, status: 'in_progress', content: [] },
    },
    {
      type: 'response.content_part.added',
      output_index: 0,
      item_id: item.id,
      content_index: 0,
      part: { ...part, text: '' },
    },
    {
      type: 'response.output_text.delta',
      output_index: 0,
      item_id: item.id,
      content_index: 0,
      delta: REPLY,
    },
    {
      type: 'response.output_text.done',
      output_index: 0,
      item_id: item.id,
      content_index: 0,
      text: REPLY,
    },
    {
      type: 'response.content_part.done',
      output_index: 0,
      item_id: item.id,
      content_index: 0,
      part,
    },
    { type: 'response.output_item.done', output_index: 0, item },
    { type: 'response.completed', response: done },
  ];
  return events.map((event, sequence_number) => [event.type, { ...event, sequence_number }]);
}

function geminiChunk(model) {
  return {
    candidates: [
      { content: { role: 'model', parts: [{ text: REPLY }] }, finishReason: 'STOP', index: 0 },
    ],
    usageMetadata: { promptTokenCount: 5, candidatesTokenCount: 1, totalTokenCount: 6 },
    modelVersion: model,
    responseId: randomUUID(),
  };
}

/** One AWS event-stream message (`application/vnd.amazon.eventstream`) with string headers. */
function eventMessage(headers, payload) {
  const headerBytes = Buffer.concat(
    Object.entries(headers).map(([name, value]) => {
      const nameBytes = Buffer.from(name);
      const valueBytes = Buffer.from(value);
      const head = Buffer.alloc(1 + nameBytes.length + 3);
      head.writeUInt8(nameBytes.length, 0);
      nameBytes.copy(head, 1);
      head.writeUInt8(7, 1 + nameBytes.length);
      head.writeUInt16BE(valueBytes.length, 2 + nameBytes.length);
      return Buffer.concat([head, valueBytes]);
    })
  );
  const body = Buffer.from(JSON.stringify(payload));
  const total = 12 + headerBytes.length + body.length + 4;
  const prelude = Buffer.alloc(12);
  prelude.writeUInt32BE(total, 0);
  prelude.writeUInt32BE(headerBytes.length, 4);
  prelude.writeUInt32BE(crc32(prelude.subarray(0, 8)), 8);
  const withoutCrc = Buffer.concat([prelude, headerBytes, body]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(withoutCrc), 0);
  return Buffer.concat([withoutCrc, crc]);
}

function eventStream(res, events) {
  res.writeHead(200, {
    'content-type': 'application/vnd.amazon.eventstream',
    'x-amzn-requestid': randomUUID(),
  });
  for (const [type, payload] of events)
    res.write(
      eventMessage(
        { ':event-type': type, ':content-type': 'application/json', ':message-type': 'event' },
        payload
      )
    );
  res.end();
}

function converse() {
  return {
    output: { message: { role: 'assistant', content: [{ text: REPLY }] } },
    stopReason: 'end_turn',
    usage: { inputTokens: 5, outputTokens: 1, totalTokens: 6 },
    metrics: { latencyMs: 1 },
  };
}

function converseEvents() {
  return [
    ['messageStart', { role: 'assistant' }],
    ['contentBlockDelta', { contentBlockIndex: 0, delta: { text: REPLY } }],
    ['contentBlockStop', { contentBlockIndex: 0 }],
    ['messageStop', { stopReason: 'end_turn' }],
    [
      'metadata',
      { usage: { inputTokens: 5, outputTokens: 1, totalTokens: 6 }, metrics: { latencyMs: 1 } },
    ],
  ];
}

/** Answer `path` in the shape its API expects; returns the shape's name. */
function answer(req, res, path, url, body) {
  let parsed = {};
  try {
    parsed = body.length ? JSON.parse(body.toString('utf8')) : {};
  } catch {
    parsed = {};
  }
  const model = typeof parsed.model === 'string' ? parsed.model : MODELS[0];
  const stream = parsed.stream === true;
  let decoded;
  try {
    decoded = decodeURIComponent(path);
  } catch {
    json(res, 400, {
      error: { type: 'bad_request', message: `stub: malformed path ${path}` },
    });
    return 'bad-request';
  }
  const trimmedDecoded = decoded.replace(/\/+$/, '') || '/';
  if (REFUSE?.test(path) || REFUSE?.test(decoded) || REFUSE?.test(trimmedDecoded)) {
    json(res, 403, { error: { type: 'forbidden', message: 'stub: route refused (STUB_REFUSE)' } });
    return 'refused';
  }

  // Bedrock runtime: /model/{id}/converse[-stream] and /model/{id}/invoke[-with-response-stream].
  const bedrock =
    /^\/model\/([^/]+)\/(converse-stream|converse|invoke-with-response-stream|invoke)$/.exec(
      decoded
    );
  if (bedrock) {
    const [, id, op] = bedrock;
    if (op === 'converse') return (json(res, 200, converse()), 'bedrock-converse');
    if (op === 'converse-stream')
      return (eventStream(res, converseEvents()), 'bedrock-converse-stream');
    if (op === 'invoke') return (json(res, 200, anthropicMessage(id)), 'bedrock-invoke');
    const chunks = anthropicEvents(id).map(([, data]) => [
      'chunk',
      { bytes: Buffer.from(JSON.stringify(data)).toString('base64') },
    ]);
    return (eventStream(res, chunks), 'bedrock-invoke-stream');
  }
  // Bedrock control plane listings.
  if (/\/foundation-models\/?$/.test(decoded))
    return (
      json(res, 200, {
        modelSummaries: MODELS.map((id) => ({
          modelId: id,
          modelName: id,
          providerName: 'stub',
          inputModalities: ['TEXT'],
          outputModalities: ['TEXT'],
          responseStreamingSupported: true,
          inferenceTypesSupported: ['ON_DEMAND'],
          modelLifecycle: { status: 'ACTIVE' },
        })),
      }),
      'bedrock-foundation-models'
    );
  if (/\/inference-profiles\/?$/.test(decoded))
    return (
      json(res, 200, {
        inferenceProfileSummaries: MODELS.map((id) => ({
          inferenceProfileId: id,
          inferenceProfileName: id,
          status: 'ACTIVE',
          type: 'SYSTEM_DEFINED',
          models: [],
        })),
      }),
      'bedrock-inference-profiles'
    );

  // Gemini (API and Vertex publishers/google) and Vertex Anthropic (rawPredict).
  const colon =
    /:(generateContent|streamGenerateContent|countTokens|rawPredict|streamRawPredict)$/.exec(
      decoded
    );
  if (colon) {
    const op = colon[1];
    const modelId = /models\/([^/:]+):/.exec(decoded)?.[1] ?? model;
    if (op === 'rawPredict') return (json(res, 200, anthropicMessage(modelId)), 'vertex-anthropic');
    if (op === 'streamRawPredict')
      return (sse(res, anthropicEvents(modelId)), 'vertex-anthropic-stream');
    if (op === 'countTokens')
      return (json(res, 200, { totalTokens: 5, input_tokens: 5 }), 'count-tokens');
    if (op === 'generateContent') return (json(res, 200, geminiChunk(modelId)), 'gemini-generate');
    if (url.searchParams.get('alt') === 'sse')
      return (sse(res, [[null, geminiChunk(modelId)]]), 'gemini-stream-sse');
    return (json(res, 200, [geminiChunk(modelId)]), 'gemini-stream-json');
  }

  // A Google service account whose `token_uri` is the stub: a fake access token.
  if (/\/token$/.test(decoded) && req.method === 'POST')
    return (
      json(res, 200, { access_token: 'stub-access-token', expires_in: 3600, token_type: 'Bearer' }),
      'oauth-token'
    );
  if (/\/messages\/count_tokens$/.test(decoded))
    return (json(res, 200, { input_tokens: 5 }), 'anthropic-count-tokens');
  if (/\/messages$/.test(decoded) && req.method === 'POST')
    return stream
      ? (sse(res, anthropicEvents(model)), 'anthropic-messages-sse')
      : (json(res, 200, anthropicMessage(model)), 'anthropic-messages');
  if (/\/chat\/completions$/.test(decoded) && req.method === 'POST')
    return stream
      ? (sse(res, chatEvents(model)), 'openai-chat-sse')
      : (json(res, 200, chatCompletion(model)), 'openai-chat');
  if (/\/responses$/.test(decoded) && req.method === 'POST')
    return stream
      ? (sse(res, responseEvents(model)), 'openai-responses-sse')
      : (json(res, 200, response(model, 'completed', true)), 'openai-responses');
  if (/\/models\/?$/.test(decoded) && req.method === 'GET')
    return (json(res, 200, modelList()), 'model-list');
  // One model (`/v1/models/{id}`, `/v1beta/models/{id}`).
  const one = /\/models\/([^/:]+)$/.exec(decoded);
  if (one && req.method === 'GET') {
    const id = one[1];
    return (
      json(res, 200, { ...modelList().data[0], id, name: `models/${id}`, displayName: id }),
      'model-get'
    );
  }
  if (/\/embeddings$/.test(decoded))
    return (
      json(res, 200, {
        object: 'list',
        data: [{ object: 'embedding', index: 0, embedding: [0, 0, 0] }],
        model,
      }),
      'openai-embeddings'
    );
  json(res, 404, {
    error: { type: 'not_found', message: `stub: no reply for ${req.method} ${path}` },
  });
  return 'unanswered';
}

function forward(req, res, path, url, body) {
  const origin = new URL(FORWARD_ORIGIN);
  const normalized = posix.normalize(decodeURIComponent(path));
  const target = new URL(path + url.search, origin);
  if (
    target.origin !== origin.origin ||
    !normalized.startsWith(FORWARD_PREFIX) ||
    !posix.normalize(decodeURIComponent(target.pathname)).startsWith(FORWARD_PREFIX)
  ) {
    json(res, 400, {
      error: { type: 'bad_request', message: `stub: malformed path ${path}` },
    });
    return Promise.resolve(400);
  }
  const headers = {};
  for (const [name, value] of Object.entries(req.headers))
    if (!DROPPED.has(name)) headers[name] = value;
  headers.authorization = `Bearer ${forwardKey}`;
  headers['content-length'] = String(body.length);
  const send = target.protocol === 'http:' ? httpRequest : httpsRequest;
  return new Promise((resolve) => {
    const upstream = send(target, { method: req.method, headers }, (reply) => {
      res.writeHead(reply.statusCode ?? 502, reply.headers);
      reply.pipe(res);
      reply.on('end', () => resolve(reply.statusCode));
    });
    upstream.on('error', (error) => {
      json(res, 502, { error: { message: `stub forward failed: ${error.code ?? error.message}` } });
      resolve(502);
    });
    upstream.end(body);
  });
}

const server = createServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const body = Buffer.concat(chunks);
  const rawUrl = req.url ?? '/';
  // An absolute URI is a request made through this as an HTTP proxy: record the host it wanted.
  let url;
  try {
    if (/^https?:\/\//.test(rawUrl)) {
      const target = new URL(rawUrl);
      record({ method: req.method, proxiedTo: target.host, path: target.pathname, refused: true });
      return json(res, 502, { error: { message: `stub: refused proxying to ${target.host}` } });
    }
    url = new URL(rawUrl, 'http://stub');
  } catch {
    json(res, 400, {
      error: { type: 'bad_request', message: `stub: malformed url ${rawUrl}` },
    });
    return record({ method: req.method, path: rawUrl, answered: 'bad-request' });
  }
  if (url.pathname === '/__stub/health') return json(res, 200, { ok: true });
  const path = routePath(url.pathname);
  const entry = {
    method: req.method,
    path: url.pathname === path ? path : `/t/{token}${path}`,
    query: queryOf(url),
    headers: Object.keys(req.headers).sort(),
    keyIn: keyPlaces(req, url),
    ...bodyFacts(body),
  };
  if (url.origin !== 'http://stub' || !isSafePath(rawUrl, path)) {
    json(res, 400, {
      error: { type: 'bad_request', message: `stub: malformed path ${path}` },
    });
    return record({ ...entry, answered: 'bad-request' });
  }
  const normalizedPath = routePath(posix.normalize(decodeURIComponent(path)));
  const trimmedPath = normalizedPath.replace(/\/+$/, '') || '/';
  if (REFUSE?.test(path) || REFUSE?.test(normalizedPath) || REFUSE?.test(trimmedPath)) {
    json(res, 403, { error: { type: 'forbidden', message: 'stub: route refused (STUB_REFUSE)' } });
    return record({ ...entry, answered: 'refused' });
  }
  if (
    FORWARD_ORIGIN &&
    path.startsWith(FORWARD_PREFIX) &&
    normalizedPath.startsWith(FORWARD_PREFIX)
  ) {
    const status = await forward(req, res, path, url, body);
    return record({ ...entry, forwardedTo: new URL(FORWARD_ORIGIN).host, status });
  }
  const shape = answer(req, res, path, url, body);
  record({ ...entry, answered: shape });
});

// A CLI that takes HTTPS_PROXY tunnels through here to a host it insists on: record and refuse.
server.on('connect', (req, socket) => {
  record({ method: 'CONNECT', proxiedTo: req.url, refused: true });
  // A client that resets the refused tunnel must not take the stub down.
  socket.on('error', () => {});
  socket.end('HTTP/1.1 403 Forbidden\r\n\r\n');
});

server.listen(PORT, HOST, () => {
  process.stderr.write(
    `gateway stub on http://${HOST}:${PORT}${FORWARD_ORIGIN ? `, forwarding ${FORWARD_PREFIX}* to ${new URL(FORWARD_ORIGIN).host}` : ''}\n`
  );
});
