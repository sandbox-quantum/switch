import type * as fs from 'node:fs/promises';
import { createServer, type IncomingHttpHeaders, type ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { elicitationAnswer, elicitationQuestions } from '../acp/elicitation';
import { FakeAppServer } from '../codex/fake-app-server';
import type { ProviderRuntimeEvent } from '../events';
import * as providerProcess from '../provider-process';
import { loginWontHelp, readiness } from '../readiness';
import * as catalogRelay from './model-catalog-relay';

vi.mock('node:fs/promises', async (original) => ({
  ...(await original<typeof fs>()),
  mkdir: async () => undefined,
  writeFile: async () => undefined,
  realpath: async (path: string) => path,
}));
const servers: FakeAppServer[] = [];
/** What the fake agent declares in `initialize`. */
const acp = {
  http: true,
  signedOut: false,
  listSignedOut: false,
  newError: 'Authentication required',
  /** Whether `session/new` comes back with no models, as agy 1.5.30 does when Google refuses its catalog. */
  noModels: false,
  /** Whether starting the process throws at once, as spawning can for a bad argument. */
  spawnThrows: false,
  /** The config options `session/new` comes back with, in place of the one model. */
  configOptions: undefined as unknown[] | undefined,
};
const spawned: Array<{ command: string; args: string[] }> = [];
vi.mock('node:child_process', () => ({
  spawn: (command: string, args: string[]) => {
    if (acp.spawnThrows) throw new Error('spawn refused its arguments');
    spawned.push({ command, args });
    const server = new FakeAppServer();
    server.replyAlways('initialize', () => ({
      agentCapabilities: {
        sessionCapabilities: { resume: {} },
        ...(acp.http ? { mcpCapabilities: { http: true } } : {}),
      },
    }));
    server.replyAlways('authenticate', () => ({}));
    server.on('message', (message: { id?: number; method?: string }) => {
      if (message.method !== 'session/list' || message.id === undefined) return;
      server.send(
        acp.listSignedOut
          ? { id: message.id, error: { code: -32000, message: 'Authentication required' } }
          : { id: message.id, result: { sessions: [] } }
      );
    });
    server.on('message', (message: { id?: number; method?: string }) => {
      if (message.method !== 'session/new' || message.id === undefined) return;
      server.send(
        acp.signedOut
          ? { id: message.id, error: { code: -32000, message: acp.newError } }
          : {
              id: message.id,
              result: {
                sessionId: 'native',
                configOptions: acp.noModels
                  ? []
                  : (acp.configOptions ?? [
                      {
                        id: 'model',
                        type: 'select',
                        options: [{ value: 'model-a', name: 'Model A' }],
                      },
                    ]),
              },
            }
      );
    });
    server.replyAlways('session/resume', () => ({}));
    server.replyAlways('session/set_mode', () => ({}));
    server.replyAlways('session/set_config_option', () => ({}));
    server.replyAlways('session/set_model', () => ({}));
    servers.push(server);
    return server;
  },
}));
const {
  ANTIGRAVITY_GATEWAY_MODEL_GONE,
  ANTIGRAVITY_GATEWAY_NO_EFFORT,
  ANTIGRAVITY_VERTEX_NO_MODELS,
  antigravityAcp,
  antigravityModelSelection,
  createAntigravityAdapter,
} = await import('./antigravity-adapter');
const { antigravityGatewayEnvironment } = await import('./gateway');
beforeEach(() => {
  servers.length = 0;
  spawned.length = 0;
  acp.signedOut = false;
  acp.listSignedOut = false;
  acp.newError = 'Authentication required';
  acp.http = true;
  acp.noModels = false;
  acp.spawnThrows = false;
  acp.configOptions = undefined;
  vi.restoreAllMocks();
});
async function setup(
  resume = false,
  switchRegistered = true,
  { binaryPath, env = {} }: { binaryPath?: string; env?: Record<string, string> } = {}
) {
  const adapter = createAntigravityAdapter(binaryPath ? { binaryPath } : {});
  const events: ProviderRuntimeEvent[] = [];
  adapter.subscribe((e) => events.push(e));
  const session = await adapter.startSession({
    sessionId: 's',
    cwd: '/work',
    runtimeMode: 'approval-required',
    env,
    mcpServers: switchRegistered
      ? {
          switch: {
            transport: 'stdio',
            command: 'node',
            args: ['server.js'],
            env: { MODE: 'test' },
          },
        }
      : {},
    connectorMcpServers: [],
    ...(resume ? { resume: { nativeSessionId: 'acp:native' } } : {}),
  });
  const server = servers.at(-1)!;
  return { adapter, events, server, session };
}
afterEach(() => {
  for (const server of servers) server.kill();
});
const flush = () => new Promise((resolve) => setImmediate(resolve));

it('registers session MCP servers and resumes the exact native session', async () => {
  const { server, session } = await setup(true);
  expect(session.nativeSessionId).toBe('acp:native');
  expect(server.received.find((m) => m.method === 'session/resume')?.params).toMatchObject({
    sessionId: 'native',
    mcpServers: [
      {
        name: 'switch',
        command: 'node',
        args: ['server.js'],
        env: [{ name: 'MODE', value: 'test' }],
      },
    ],
  });
});

it('preserves tool metadata through sparse updates and ignores replay and other sessions', async () => {
  const { adapter, events, server } = await setup();
  const update = (sessionId: string, update: Record<string, unknown>) =>
    server.notify('session/update', { sessionId, update });
  update('native', {
    sessionUpdate: 'agent_message_chunk',
    content: { type: 'text', text: 'replay' },
  });
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'hello' });
  update('other', {
    sessionUpdate: 'agent_message_chunk',
    content: { type: 'text', text: 'wrong' },
  });
  update('native', {
    sessionUpdate: 'tool_call',
    toolCallId: 'tool',
    kind: 'execute',
    title: 'Run build',
    status: 'in_progress',
  });
  update('native', {
    sessionUpdate: 'tool_call_update',
    toolCallId: 'tool',
    status: 'completed',
    content: [{ type: 'content', content: { type: 'text', text: 'OK' } }],
  });
  expect(events.filter((e) => e.type === 'content.delta')).toEqual([]);
  expect(events.find((e) => e.type === 'item.completed')).toMatchObject({
    item: {
      id: 'tool',
      type: 'command_execution',
      title: 'Run build',
      status: 'completed',
      text: 'OK',
    },
  });
});

it('answers the offered permission ID and excludes persistent permissions', async () => {
  const { adapter, events, server } = await setup();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'write' });
  server.send({
    id: 99,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: { kind: 'edit', title: 'Edit marker', toolCallId: 'edit' },
      options: [
        { optionId: 'once', name: 'Allow once', kind: 'allow_once' },
        { optionId: 'save', name: 'Allow for future sessions', kind: 'allow_always' },
        { optionId: 'session', name: 'Allow this session', kind: 'allow_always' },
      ],
    },
  });
  const request = events.find((e) => e.type === 'request.opened');
  if (!request || request.type !== 'request.opened') throw new Error('missing approval');
  expect(request.options.map((o) => o.label)).not.toContain('Allow for future sessions');
  await adapter.respondToRequest('s', request.requestId, 'acceptForSession');
  await flush();
  expect(server.received.find((m) => m.id === 99)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'session' },
  });
});

it('interrupts the native turn, cancels pending approvals and waits for cancellation before draining', async () => {
  const { adapter, events, server } = await setup();
  await adapter.sendTurn({ sessionId: 's', turnId: 'one', text: 'first' });
  const prompt = await server.waitFor('session/prompt');
  server.send({
    id: 98,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: { title: 'Run', kind: 'execute', toolCallId: 'tool' },
      options: [],
    },
  });
  await flush();
  // Waiting on an approval, the turn cannot be steered, so this one queues.
  await adapter.sendTurn({ sessionId: 's', turnId: 'two', text: 'second' });
  await adapter.interruptTurn('s');
  await flush();
  expect(server.received.find((m) => m.method === 'session/cancel')?.params).toEqual({
    sessionId: 'native',
  });
  expect(server.received.find((m) => m.id === 98)?.result).toEqual({
    outcome: { outcome: 'cancelled' },
  });
  expect(server.received.filter((m) => m.method === 'session/prompt')).toHaveLength(1);
  server.send({ id: prompt.id, result: { stopReason: 'cancelled' } });
  await flush();
  expect(events.find((e) => e.type === 'turn.completed')).toMatchObject({
    turnId: 'one',
    outcome: 'interrupted',
  });
  expect(server.received.filter((m) => m.method === 'session/prompt')).toHaveLength(2);
});

it('settles active and queued turns on process exit without starting another prompt', async () => {
  const { adapter, events, server } = await setup();
  await adapter.sendTurn({ sessionId: 's', turnId: 'one', text: 'first' });
  await server.waitFor('session/prompt');
  server.send({
    id: 98,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: { title: 'Run', kind: 'execute', toolCallId: 'tool' },
      options: [],
    },
  });
  await flush();
  // Waiting on an approval, the turn cannot be steered, so this one queues.
  await adapter.sendTurn({ sessionId: 's', turnId: 'two', text: 'second' });
  server.kill('SIGKILL');
  await flush();
  expect(adapter.hasSession('s')).toBe(false);
  expect(events.filter((e) => e.type === 'turn.completed').map((e) => e.outcome)).toEqual([
    'error',
    'error',
  ]);
  expect(server.received.filter((m) => m.method === 'session/prompt')).toHaveLength(1);
});

it('finishes streamed assistant messages so the transcript stops showing writing', async () => {
  const { adapter, events, server } = await setup();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'hello' });
  const prompt = await server.waitFor('session/prompt');
  server.notify('session/update', {
    sessionId: 'native',
    update: { sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: 'Hello' } },
  });
  server.send({ id: prompt.id, result: { stopReason: 'end_turn' } });
  await flush();
  const delta = events.find((e) => e.type === 'content.delta');
  if (!delta || delta.type !== 'content.delta') throw new Error('missing delta');
  const started = events.findIndex(
    (event) => event.type === 'item.started' && event.item.id === delta.itemId
  );
  expect(started).toBeGreaterThanOrEqual(0);
  expect(started).toBeLessThan(events.indexOf(delta));
  expect(events.find((e) => e.type === 'item.completed')).toMatchObject({
    item: { id: delta.itemId, type: 'assistant_message', status: 'completed', text: 'Hello' },
  });
});

it('serializes turns submitted synchronously by completion listeners', async () => {
  const { adapter, server, events } = await setup();
  adapter.subscribe((e) => {
    if (e.type === 'turn.completed' && e.turnId === 'one') {
      void adapter.sendTurn({ sessionId: 's', turnId: 'two', text: 'second' });
      void adapter.sendTurn({ sessionId: 's', turnId: 'three', text: 'third' });
    }
  });
  await adapter.sendTurn({ sessionId: 's', turnId: 'one', text: 'first' });
  const prompt = server.received.find((m) => m.method === 'session/prompt')!;
  server.send({ id: prompt.id, result: { stopReason: 'end_turn' } });
  await flush();
  expect(server.received.filter((m) => m.method === 'session/prompt')).toHaveLength(2);
  expect(events.at(-1)).toMatchObject({ type: 'session.state.changed', status: 'running' });
});

it('runs Google’s agy as `agy acp`, signed in by agy itself', async () => {
  const { server } = await setup();
  expect(spawned).toEqual([{ command: 'agy', args: ['acp'] }]);
  expect(server.received.slice(0, 2).map((m) => m.method)).toEqual(['initialize', 'session/new']);
});
it('signs agy in with the Gemini API key only when agy could not sign itself in', async () => {
  acp.listSignedOut = true;
  const { server } = await setup(false, true, { env: { GEMINI_API_KEY: 'placeholder' } });
  expect(server.received.slice(0, 4).map((m) => m.method)).toEqual([
    'initialize',
    'session/list',
    'authenticate',
    'session/new',
  ]);
  expect(server.received[2]?.params).toEqual({ methodId: 'gemini-api-key' });
});
it('leaves a signed-in agy on its own sign-in when GEMINI_API_KEY is also set', async () => {
  // agy keeps the method it is sent: authenticating would replace the
  // user's Google sign-in with the key for every later run.
  const { server } = await setup(false, true, { env: { GEMINI_API_KEY: 'placeholder' } });
  expect(server.received.slice(0, 3).map((m) => m.method)).toEqual([
    'initialize',
    'session/list',
    'session/new',
  ]);
  expect(server.received.some((m) => m.method === 'authenticate')).toBe(false);
});
it('authenticates a legacy antigravity-acp install once before creating the session', async () => {
  const { server } = await setup(false, true, { binaryPath: '/home/u/.local/bin/antigravity-acp' });
  expect(spawned).toEqual([{ command: '/home/u/.local/bin/antigravity-acp', args: [] }]);
  expect(server.received.slice(0, 3).map((m) => m.method)).toEqual([
    'initialize',
    'authenticate',
    'session/new',
  ]);
  expect(server.received[1]?.params).toEqual({ methodId: 'oauth-personal' });
});
it('picks the session mode among the modes agy advertises', () => {
  const agy = {
    availableModes: [{ id: 'default' }, { id: 'accept-edits' }, { id: 'auto' }, { id: 'plan' }],
  };
  expect(antigravityAcp.sessionMode?.('approval-required', agy)).toBe('default');
  expect(antigravityAcp.sessionMode?.('auto-accept-edits', agy)).toBe('accept-edits');
  expect(antigravityAcp.sessionMode?.('auto', agy)).toBe('auto');
  // Full access is the adapter approving every request, in agy's default mode.
  expect(antigravityAcp.sessionMode?.('full-access', agy)).toBe('default');
});
it('falls back to accept-edits when auto mode is unavailable', () => {
  const agyWithoutAuto = {
    availableModes: [{ id: 'default' }, { id: 'accept-edits' }, { id: 'plan' }],
  };
  expect(antigravityAcp.sessionMode?.('auto', agyWithoutAuto)).toBe('accept-edits');
});
it('keeps the legacy runtime’s auto-edit and yolo modes', () => {
  const legacy = { availableModes: [{ id: 'default' }, { id: 'auto_edit' }, { id: 'yolo' }] };
  expect(antigravityAcp.sessionMode?.('approval-required', legacy)).toBe('default');
  expect(antigravityAcp.sessionMode?.('auto-accept-edits', legacy)).toBe('auto_edit');
  expect(antigravityAcp.sessionMode?.('auto', legacy)).toBe('auto_edit');
  expect(antigravityAcp.sessionMode?.('full-access', legacy)).toBe('yolo');
});
it('sends no mode when the session advertised none, whichever runtime it is', () => {
  expect(antigravityAcp.sessionMode?.('auto', undefined)).toBeUndefined();
  expect(antigravityAcp.sessionMode?.('full-access', { availableModes: [] })).toBeUndefined();
});
it('tells each runtime’s own sign-in command', () => {
  expect(antigravityAcp.loginCommandFor?.('/home/u/.local/bin/agy')).toBe('agy acp --login');
  expect(antigravityAcp.loginCommandFor?.('C:\\Users\\u\\AppData\\Local\\agy\\bin\\agy.exe')).toBe(
    'agy acp --login'
  );
  expect(antigravityAcp.loginCommandFor?.('/home/u/.local/bin/antigravity-acp')).toBe(
    'antigravity-acp --login'
  );
});
it('tells a signed-out agy session how to sign in', async () => {
  acp.signedOut = true;
  await expect(
    createAntigravityAdapter().startSession({
      sessionId: 'signed-out',
      cwd: '/work',
      runtimeMode: 'approval-required',
      env: {},
      mcpServers: {},
      connectorMcpServers: [],
    })
  ).rejects.toThrow('Run agy acp --login on this device to sign in.');
});
it('does not send someone to sign in for an MCP server’s or tool’s authorization failing', async () => {
  acp.signedOut = true;
  acp.newError = 'authorization denied for MCP server github';
  const start = createAntigravityAdapter().startSession({
    sessionId: 'mcp-auth',
    cwd: '/work',
    runtimeMode: 'approval-required',
    env: {},
    mcpServers: {},
    connectorMcpServers: [],
  });
  await expect(start).rejects.toThrow('authorization denied for MCP server github');
  await expect(start).rejects.not.toThrow('Sign in on the execution machine');
});
it('points a signed-out legacy session at the legacy sign-in command', async () => {
  acp.signedOut = true;
  await expect(
    createAntigravityAdapter({ binaryPath: '/home/u/.local/bin/antigravity-acp' }).startSession({
      sessionId: 'legacy-signed-out',
      cwd: '/work',
      runtimeMode: 'approval-required',
      env: {},
      mcpServers: {},
      connectorMcpServers: [],
    })
  ).rejects.toThrow('Run antigravity-acp --login on this device to sign in.');
});
it('refuses legacy CLI conversation IDs before starting a process', async () => {
  await expect(
    createAntigravityAdapter().startSession({
      sessionId: 'legacy',
      cwd: '/work',
      runtimeMode: 'approval-required',
      env: {},
      mcpServers: {},
      connectorMcpServers: [],
      resume: { nativeSessionId: 'old-cli' },
    })
  ).rejects.toThrow('previous Antigravity CLI');
  expect(servers).toHaveLength(0);
});
it('gets models from ACP initialization and uses native config selection', async () => {
  const { adapter, server } = await setup();
  expect(await adapter.listModels('s')).toMatchObject([{ id: 'model-a' }]);
  await adapter.setModel('s', { id: 'model-a' });
  expect(server.received.find((m) => m.method === 'session/set_config_option')?.params).toEqual({
    sessionId: 'native',
    configId: 'model',
    value: 'model-a',
  });
});
it('answers native questions with the offered option ID', async () => {
  const { adapter, server, events } = await setup();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'question' });
  server.send({
    id: 99,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: { toolCallId: 'interaction_1', title: 'Choose' },
      options: [{ optionId: 'yes', name: 'Yes', kind: 'allow_once' }],
    },
  });
  const event = events.find((e) => e.type === 'user-input.requested');
  if (!event || event.type !== 'user-input.requested') throw new Error('Missing question');
  await expect(
    adapter.respondToUserInput('s', event.requestId, { interaction_1: 'invented' })
  ).rejects.toThrow('offered');
  await adapter.respondToUserInput('s', event.requestId, { interaction_1: 'yes' });
  await flush();
  expect(server.received.find((m) => m.id === 99)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'yes' },
  });
});

// What agy 1.5 sends for its ask_question tool, recorded from `agy acp`.
const agyQuestion = {
  sessionId: 'native',
  toolCallId: 'call_1',
  mode: 'form',
  message: 'The agent has a question.',
  requestedSchema: {
    type: 'object',
    properties: {
      q1: {
        type: 'string',
        title: 'Which color?',
        oneOf: [
          { const: '1', title: 'red' },
          { const: '2', title: 'green' },
          { const: '3', title: 'blue' },
        ],
      },
      q1_other: {
        type: 'string',
        title: 'Other',
        description: 'Optional free-form answer to: Which color?',
      },
    },
  },
};
it('announces form elicitation and answers agy questions through it', async () => {
  const { adapter, server, events } = await setup();
  expect(server.received[0]?.params).toMatchObject({
    clientCapabilities: { elicitation: { form: {} } },
  });
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'question' });
  server.send({ id: 98, method: 'elicitation/create', params: agyQuestion });
  await flush();
  const event = events.find((e) => e.type === 'user-input.requested');
  if (!event || event.type !== 'user-input.requested') throw new Error('Missing question');
  expect(event.questions).toEqual([
    {
      id: 'q1',
      question: 'Which color?',
      options: [
        { value: '1', label: 'red' },
        { value: '2', label: 'green' },
        { value: '3', label: 'blue' },
      ],
      multiSelect: false,
      allowCustomAnswer: true,
    },
  ]);
  await adapter.respondToUserInput('s', event.requestId, { q1: '2' });
  await flush();
  expect(server.received.find((m) => m.id === 98)?.result).toEqual({
    action: 'accept',
    content: { q1: '2' },
  });
});
it('sends a typed answer to agy as the question’s Other field', async () => {
  // Measured against agy 1.5.1: it takes `q1_other` with `q1` left out.
  const { adapter, server, events } = await setup();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'question' });
  server.send({ id: 96, method: 'elicitation/create', params: agyQuestion });
  await flush();
  const event = events.find((e) => e.type === 'user-input.requested');
  if (!event || event.type !== 'user-input.requested') throw new Error('Missing question');
  await adapter.respondToUserInput('s', event.requestId, { q1: 'purple' });
  await flush();
  expect(server.received.find((m) => m.id === 96)?.result).toEqual({
    action: 'accept',
    content: { q1_other: 'purple' },
  });
});
it('refuses typed text for a question that offers none', async () => {
  const { adapter, server, events } = await setup();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'question' });
  const { q1 } = agyQuestion.requestedSchema.properties;
  server.send({
    id: 95,
    method: 'elicitation/create',
    params: { ...agyQuestion, requestedSchema: { type: 'object', properties: { q1 } } },
  });
  await flush();
  const event = events.find((e) => e.type === 'user-input.requested');
  if (!event || event.type !== 'user-input.requested') throw new Error('Missing question');
  expect(event.questions[0]?.allowCustomAnswer).toBe(false);
  await expect(adapter.respondToUserInput('s', event.requestId, { q1: 'purple' })).rejects.toThrow(
    'choose one of the offered answers'
  );
});
it('asks a form’s free-text fields too, rather than declining the form', () => {
  const request = {
    message: 'Details?',
    requestedSchema: {
      properties: {
        name: { type: 'string', title: 'Your name' },
        count: { type: 'integer', title: 'How many?' },
      },
    },
  };
  expect(elicitationQuestions(request)).toEqual([
    {
      id: 'name',
      question: 'Your name',
      options: [],
      multiSelect: false,
      allowCustomAnswer: true,
    },
    {
      id: 'count',
      question: 'How many?',
      options: [],
      multiSelect: false,
      allowCustomAnswer: true,
    },
  ]);
  expect(
    elicitationAnswer(request, [
      { questionId: 'name', values: [], custom: 'Ada' },
      { questionId: 'count', values: [], custom: '3' },
    ])
  ).toEqual({ action: 'accept', content: { name: 'Ada', count: 3 } });
});
it('answers with the values the schema offered, numbers and booleans included', () => {
  const request = {
    requestedSchema: {
      properties: {
        size: { type: 'number', title: 'Size', enum: [1, 2] },
        level: { type: 'integer', oneOf: [{ const: 5, title: 'High' }] },
        ok: { type: 'boolean', title: 'Proceed?' },
      },
    },
  };
  expect(elicitationQuestions(request).map((q) => q.options)).toEqual([
    [
      { value: '1', label: '1' },
      { value: '2', label: '2' },
    ],
    [{ value: '5', label: 'High' }],
    [
      { value: 'true', label: 'Yes' },
      { value: 'false', label: 'No' },
    ],
  ]);
  expect(
    elicitationAnswer(request, [
      { questionId: 'size', values: ['2'] },
      { questionId: 'level', values: ['5'] },
      { questionId: 'ok', values: ['false'] },
    ])
  ).toEqual({ action: 'accept', content: { size: 2, level: 5, ok: false } });
});
it('leaves out a question answered with nothing rather than sending undefined', () => {
  const request = agyQuestion;
  expect(elicitationAnswer(request, [{ questionId: 'q1', values: [] }])).toEqual({
    action: 'accept',
    content: {},
  });
});
it('answers several choices for an array field', () => {
  const questions = elicitationQuestions({
    requestedSchema: {
      properties: {
        q1: { type: 'array', title: 'Which?', items: { anyOf: [{ const: 'a' }, { const: 'b' }] } },
      },
    },
  });
  expect(questions[0]).toMatchObject({
    multiSelect: true,
    options: [{ value: 'a' }, { value: 'b' }],
  });
  expect(
    elicitationAnswer(
      {
        requestedSchema: {
          properties: {
            q1: { type: 'array', items: { anyOf: [{ const: 'a' }, { const: 'b' }] } },
          },
        },
      },
      [{ questionId: 'q1', values: ['a', 'b'] }]
    )
  ).toEqual({
    action: 'accept',
    content: { q1: ['a', 'b'] },
  });
});
it('cancels an elicitation the turn ends before answering', async () => {
  const { adapter, server } = await setup();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'question' });
  server.send({ id: 97, method: 'elicitation/create', params: agyQuestion });
  await flush();
  await adapter.interruptTurn('s');
  await flush();
  expect(server.received.find((m) => m.id === 97)?.result).toEqual({ action: 'cancel' });
});

it('auto-approves Switch MCP calls with bypass off using provider metadata', async () => {
  const { adapter, events, server } = await setup();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'connect' });
  const options = [{ optionId: 'once', name: 'Allow once', kind: 'allow_once' }];
  server.send({
    id: 90,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: {
        toolCallId: 'call',
        kind: 'other',
        _meta: { is_mcp_tool_call: true, mcp: { server: 'switch', tool: 'connect_to_room' } },
      },
      options,
    },
  });
  await flush();
  expect(server.received.find((m) => m.id === 90)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'once' },
  });
  expect(events.filter((e) => e.type === 'request.opened')).toHaveLength(0);
  for (const [id, toolCall] of [
    [91, { toolCallId: 'unidentified', title: 'switch_connect_to_room', kind: 'execute' }],
    [
      92,
      {
        toolCallId: 'other-server',
        _meta: { is_mcp_tool_call: true, mcp: { server: 'other', tool: 'connect_to_room' } },
      },
    ],
  ] as const) {
    server.send({
      id,
      method: 'session/request_permission',
      params: {
        sessionId: 'native',
        toolCall,
        options,
      },
    });
  }
  expect(events.filter((e) => e.type === 'request.opened')).toHaveLength(2);
});

it('keeps approval for Switch metadata when Switch was not registered by the session', async () => {
  const { adapter, events, server } = await setup(false, false);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'connect' });
  server.send({
    id: 93,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: {
        toolCallId: 'call',
        _meta: { is_mcp_tool_call: true, mcp: { server: 'switch', tool: 'connect_to_room' } },
      },
      options: [{ optionId: 'once', name: 'Allow once', kind: 'allow_once' }],
    },
  });
  expect(events.filter((e) => e.type === 'request.opened')).toHaveLength(1);
});

it('recognizes MCP servers from tool name when _meta is absent', () => {
  const servers = new Set(['switch', 'echo', 'a', 'a_b']);
  expect(
    antigravityAcp.mcpServerOf?.(
      { toolCallId: 'call_1', name: 'mcp_switch_post_message' } as any,
      servers
    )
  ).toBe('switch');
  expect(
    antigravityAcp.mcpServerOf?.({ toolCallId: 'call_2', name: 'mcp_echo_send' } as any, servers)
  ).toBe('echo');
  expect(
    antigravityAcp.mcpServerOf?.({ toolCallId: 'call_3', name: 'regular_tool' } as any, servers)
  ).toBeUndefined();
  expect(
    antigravityAcp.mcpServerOf?.(
      { toolCallId: 'call_4', name: 'mcp_unregistered_tool' } as any,
      servers
    )
  ).toBeUndefined();
  // Longest prefix wins when server names overlap
  expect(
    antigravityAcp.mcpServerOf?.({ toolCallId: 'call_5', name: 'mcp_a_b_tool' } as any, servers)
  ).toBe('a_b');
});

it('auto-approves Switch MCP calls using tool name when _meta is absent', async () => {
  const { adapter, events, server } = await setup();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'connect' });
  server.send({
    id: 95,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: {
        toolCallId: 'call_new',
        name: 'mcp_switch_connect_to_room',
        kind: 'other',
        title: 'Run mcp_switch_connect_to_room',
      },
      options: [{ optionId: 'once', name: 'Allow once', kind: 'allow_once' }],
    },
  });
  await flush();
  expect(server.received.find((m) => m.id === 95)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'once' },
  });
  expect(events.filter((e) => e.type === 'request.opened')).toHaveLength(0);
});

const httpSwitch = {
  switch: {
    transport: 'http' as const,
    url: 'http://127.0.0.1:4567/mcp',
    headers: { Authorization: 'Bearer per-session' },
  },
};

it('registers an HTTP MCP server with its headers when the agent declares HTTP', async () => {
  const adapter = createAntigravityAdapter();
  await adapter.startSession({
    sessionId: 'http',
    cwd: '/work',
    runtimeMode: 'approval-required',
    env: {},
    mcpServers: httpSwitch,
    connectorMcpServers: [],
  });
  expect(servers.at(-1)!.received.find((m) => m.method === 'session/new')?.params).toMatchObject({
    mcpServers: [
      {
        name: 'switch',
        type: 'http',
        url: 'http://127.0.0.1:4567/mcp',
        headers: [{ name: 'Authorization', value: 'Bearer per-session' }],
      },
    ],
  });
});

it('registers an HTTP MCP server when agy does not declare HTTP, as agy 1.5 does not', async () => {
  acp.http = false;
  const adapter = createAntigravityAdapter();
  await adapter.startSession({
    sessionId: 'no-http',
    cwd: '/work',
    runtimeMode: 'approval-required',
    env: {},
    mcpServers: httpSwitch,
    connectorMcpServers: [],
  });
  expect(servers.at(-1)!.received.find((m) => m.method === 'session/new')?.params).toMatchObject({
    mcpServers: [{ name: 'switch', type: 'http', url: 'http://127.0.0.1:4567/mcp' }],
  });
});

it('auto-approves calls to any MCP server the session registered, not only Switch', async () => {
  const adapter = createAntigravityAdapter();
  const events: ProviderRuntimeEvent[] = [];
  adapter.subscribe((e) => events.push(e));
  await adapter.startSession({
    sessionId: 'echo',
    cwd: '/work',
    runtimeMode: 'approval-required',
    env: {},
    mcpServers: { echo: { transport: 'stdio', command: 'node', args: ['echo.js'] } },
    connectorMcpServers: [],
  });
  const server = servers.at(-1)!;
  await adapter.sendTurn({ sessionId: 'echo', turnId: 't', text: 'echo' });
  server.send({
    id: 94,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: {
        toolCallId: 'call',
        _meta: { is_mcp_tool_call: true, mcp: { server: 'echo', tool: 'echo' } },
      },
      options: [{ optionId: 'once', name: 'Allow once', kind: 'allow_once' }],
    },
  });
  await flush();
  expect(server.received.find((m) => m.id === 94)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'once' },
  });
  expect(events.filter((e) => e.type === 'request.opened')).toHaveLength(0);
});

it('fails a Vertex AI session agy offered no models, saying why, rather than ask for a model agy does not know', async () => {
  acp.noModels = true;
  const start = createAntigravityAdapter().startSession({
    sessionId: 'no-models',
    cwd: '/work',
    runtimeMode: 'approval-required',
    env: { AGY_ADC_AUTH: 'true', GOOGLE_CLOUD_PROJECT: 'p' },
    mcpServers: {},
    connectorMcpServers: [],
    model: { id: 'gemini-4-carbon-medium' },
  });
  await expect(start).rejects.toThrow(
    'Antigravity offered no models for this session, so it cannot run gemini-4-carbon-medium.'
  );
  await expect(start).rejects.toThrow(ANTIGRAVITY_VERTEX_NO_MODELS);
  expect(servers.at(-1)!.received.some((m) => m.method === 'session/set_config_option')).toBe(
    false
  );
});

it('closes the relay when agy cannot even be started', async () => {
  acp.spawnThrows = true;
  const close = vi.fn(async () => {});
  vi.spyOn(catalogRelay, 'startModelCatalogRelay').mockResolvedValue({
    url: 'http://127.0.0.1:1',
    close,
  });
  await expect(
    createAntigravityAdapter().startSession({
      sessionId: 'no-spawn',
      cwd: '/work',
      runtimeMode: 'approval-required',
      env: { AGY_ADC_AUTH: 'true', GOOGLE_CLOUD_PROJECT: 'p' },
      mcpServers: {},
      connectorMcpServers: [],
    })
  ).rejects.toThrow('spawn refused its arguments');
  expect(close).toHaveBeenCalledOnce();
});

it('asks for the model as before when agy signed in any other way offered no models', async () => {
  acp.noModels = true;
  const adapter = createAntigravityAdapter();
  await adapter.startSession({
    sessionId: 'google-sign-in',
    cwd: '/work',
    runtimeMode: 'approval-required',
    env: {},
    mcpServers: {},
    connectorMcpServers: [],
    model: { id: 'gemini-4-carbon-medium' },
  });
  expect(servers.at(-1)!.received.find((m) => m.method === 'session/set_model')?.params).toEqual({
    sessionId: 'native',
    modelId: 'gemini-4-carbon-medium',
  });
});

it('starts a session agy offered no models when no model was asked for', async () => {
  acp.noModels = true;
  const { adapter } = await setup(false, false);
  expect(await adapter.listModels('s')).toEqual([]);
});

it('explains agy’s own words for a model list Google refused', () => {
  expect(
    antigravityAcp.explainFailure!(
      'Failed to send user message: fetching BAIC default config: PERMISSION_DENIED (code 403)',
      {}
    )
  ).toBe(ANTIGRAVITY_VERTEX_NO_MODELS);
  // agy says this for any sign-in that could not list models, so it is not taken for Vertex AI.
  expect(
    antigravityAcp.explainFailure!('Error: timed out waiting for available models', {})
  ).toBeUndefined();
  expect(antigravityAcp.explainFailure!('Quota exceeded', {})).toBeUndefined();
});

it('gives no Google role as the reason a session on a gateway has no models', () => {
  const said = 'Antigravity offered no models for this session, so it cannot run gemini-4-neon.';
  expect(antigravityAcp.explainFailure!(said, {})).toBe(ANTIGRAVITY_VERTEX_NO_MODELS);
  expect(
    antigravityAcp.explainFailure!(
      said,
      antigravityGatewayEnvironment('http://127.0.0.1:8091', 'agent-token')
    )
  ).toBeUndefined();
});

describe('a model chosen before Antigravity ran on a box’s gateway', () => {
  const gateway = () => antigravityGatewayEnvironment('http://127.0.0.1:8091', 'agent-token');

  it('fails the session start saying the gateway offers other models', async () => {
    const start = createAntigravityAdapter().startSession({
      sessionId: 'gone',
      cwd: '/work',
      runtimeMode: 'approval-required',
      env: gateway(),
      mcpServers: {},
      connectorMcpServers: [],
      model: { id: 'gemini-4-neon-high' },
    });
    await expect(start).rejects.toThrow('Unavailable model: gemini-4-neon-high');
    await expect(start).rejects.toThrow(ANTIGRAVITY_GATEWAY_MODEL_GONE);
  });

  it('fails a turn that asks for it, saying the same', async () => {
    const { adapter, events } = await setup(false, false, { env: gateway() });
    await adapter.sendTurn({
      sessionId: 's',
      turnId: 't',
      text: 'hello',
      model: { id: 'gemini-4-neon-high' },
    });
    await flush();
    const completed = events.find((e) => e.type === 'turn.completed');
    expect(completed).toMatchObject({ outcome: 'error' });
    expect(JSON.stringify(completed)).toContain('gemini-3.1-flash-lite. Choose the model again.');
  });

  it('is not explained that way off the gateway, where agy names its own models', () => {
    expect(
      antigravityAcp.explainFailure!('Unavailable model: gemini-4-neon-high', {})
    ).toBeUndefined();
  });
});

describe('an agent’s reasoning effort and terminal sandbox', () => {
  /** What a signed-in agy offers: its models, and the current one's reasoning efforts. */
  const signedIn = (levels: string[]) => [
    {
      id: 'model',
      type: 'select',
      currentValue: 'gemini-4-neon',
      options: [
        { value: 'gemini-4-neon', name: 'Gemini 4 Neon' },
        { value: 'gemini-3.1-pro', name: 'Gemini 3.1 Pro' },
      ],
    },
    {
      id: 'thought_level',
      type: 'select',
      category: 'thought_level',
      currentValue: 'medium',
      options: levels.map((value) => ({ value, name: value })),
    },
  ];
  const start = (
    input: {
      model?: { id: string; options?: Record<string, string> };
      settings?: Record<string, string>;
      env?: Record<string, string>;
    },
    binaryPath?: string
  ) =>
    createAntigravityAdapter(binaryPath ? { binaryPath } : {}).startSession({
      sessionId: 's',
      cwd: '/work',
      runtimeMode: 'approval-required',
      env: {},
      mcpServers: {},
      connectorMcpServers: [],
      ...input,
    });
  const configSet = () =>
    servers
      .at(-1)!
      .received.filter((m) => m.method === 'session/set_config_option')
      .map((m) => m.params);

  it('sets the effort as agy’s thought level when a session starts on agy’s own model', async () => {
    acp.configOptions = signedIn(['low', 'medium', 'high', 'xhigh']);
    await start({ settings: { effort: 'xhigh' } });
    expect(configSet()).toEqual([
      { sessionId: 'native', configId: 'thought_level', value: 'xhigh' },
    ]);
  });

  it('sets it after the model the agent runs', async () => {
    acp.configOptions = signedIn(['low', 'medium', 'high', 'xhigh']);
    await start({
      model: { id: 'gemini-4-neon', options: { effort: 'high' } },
      settings: { effort: 'high' },
    });
    expect(configSet()).toEqual([
      { sessionId: 'native', configId: 'model', value: 'gemini-4-neon' },
      { sessionId: 'native', configId: 'thought_level', value: 'high' },
    ]);
  });

  it('keeps the effort a model was picked with over the agent’s setting', async () => {
    acp.configOptions = signedIn(['low', 'medium', 'high', 'xhigh']);
    await start({
      model: { id: 'gemini-4-neon', options: { thought_level: 'low' } },
      settings: { effort: 'high' },
    });
    expect(configSet()).toEqual([
      { sessionId: 'native', configId: 'model', value: 'gemini-4-neon' },
      { sessionId: 'native', configId: 'thought_level', value: 'low' },
    ]);
  });

  it('does not start on an effort the model does not take, and says which it takes', async () => {
    acp.configOptions = signedIn(['low', 'high']);
    await expect(start({ settings: { effort: 'xhigh' } })).rejects.toThrow(
      "Antigravity does not offer 'xhigh' for its 'thought_level' option; it offers low, high."
    );
  });

  it('runs a model agy lists as a variant as that model at the variant’s effort', async () => {
    acp.configOptions = signedIn(['low', 'medium', 'high', 'xhigh']);
    const adapter = createAntigravityAdapter();
    await adapter.startSession({
      sessionId: 's',
      cwd: '/work',
      runtimeMode: 'approval-required',
      env: {},
      mcpServers: {},
      connectorMcpServers: [],
      model: { id: 'gemini-4-neon-high' },
    });
    expect(configSet()).toEqual([
      { sessionId: 'native', configId: 'model', value: 'gemini-4-neon' },
      { sessionId: 'native', configId: 'thought_level', value: 'high' },
    ]);
    await adapter.setModel('s', { id: 'gemini-3.1-pro-low' });
    expect(configSet().slice(2)).toEqual([
      { sessionId: 'native', configId: 'model', value: 'gemini-3.1-pro' },
      { sessionId: 'native', configId: 'thought_level', value: 'low' },
    ]);
  });

  it('reads a model as a variant only when agy offers its base and not the model itself', () => {
    const offered = [
      { id: 'gemini-4-neon', label: 'Gemini 4 Neon', options: {} },
      { id: 'gemini-3.1-flash-lite', label: 'Gemini 3.1 Flash Lite', options: {} },
      { id: 'gemini-3.1-flash-high', label: 'Gemini 3.1 Flash High', options: {} },
    ];
    expect(antigravityModelSelection('gemini-4-neon-xhigh', offered, {})).toEqual({
      id: 'gemini-4-neon',
      options: { effort: 'xhigh' },
    });
    expect(antigravityModelSelection('gemini-4-neon', offered, {})).toBeUndefined();
    expect(antigravityModelSelection('gemini-3.1-flash-high', offered, {})).toBeUndefined();
    expect(antigravityModelSelection('gemini-3.1-flash-lite', offered, {})).toBeUndefined();
    expect(antigravityModelSelection('gemini-5-high', offered, {})).toBeUndefined();
    expect(
      antigravityModelSelection(
        'gemini-4-neon-high',
        offered,
        antigravityGatewayEnvironment('http://127.0.0.1:8091', 'agent-token')
      )
    ).toBeUndefined();
  });

  it('does not start on a box’s gateway, where a session has no effort to set, and says so', async () => {
    const started = start({
      settings: { effort: 'high' },
      env: antigravityGatewayEnvironment('http://127.0.0.1:8091', 'agent-token'),
    });
    await expect(started).rejects.toThrow("Antigravity offers no 'effort' option for");
    await expect(started).rejects.toThrow(ANTIGRAVITY_GATEWAY_NO_EFFORT);
  });

  it('starts agy with its sandbox on or off, and without the flag when the agent sets neither', async () => {
    await start({ settings: { sandbox: 'true' } });
    await start({ settings: { sandbox: 'false' } });
    await start({});
    expect(spawned.map((process) => process.args)).toEqual([
      ['acp', '--sandbox'],
      ['acp', '--sandbox=false'],
      ['acp'],
    ]);
    expect(configSet()).toEqual([]);
  });

  it('does not start the legacy runtime with a sandbox setting it cannot apply', async () => {
    await expect(
      start({ settings: { sandbox: 'true' } }, '/home/u/.local/bin/antigravity-acp')
    ).rejects.toThrow('which only Google’s agy CLI takes');
    expect(spawned).toEqual([]);
  });
});

describe('trying a Vertex AI login on a box’s gateway', () => {
  /** A stand-in gateway: answers each call with `answer`, recording what came. */
  async function gatewayAnswering(answer: (res: ServerResponse) => void) {
    const seen: { url: string; headers: IncomingHttpHeaders; body: string }[] = [];
    const server = createServer((req, res) => {
      let body = '';
      req.on('data', (chunk: Buffer) => {
        body += chunk.toString('utf8');
      });
      req.on('end', () => {
        seen.push({ url: req.url ?? '', headers: req.headers, body });
        answer(res);
      });
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    const endpoint = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    return {
      seen,
      env: antigravityGatewayEnvironment(endpoint, 'swpg_probe-token'),
      close: () => new Promise<void>((resolve) => server.close(() => resolve())),
    };
  }
  const json = (status: number, body: unknown) => (res: ServerResponse) => {
    res.writeHead(status, { 'content-type': 'application/json' });
    res.end(JSON.stringify(body));
  };
  const check = (env: Record<string, string>) => ({ binaryPath: 'agy', cwd: '/work', env });

  it('sends one small prompt through the gateway, as agy would, and is signed in when Vertex answers', async () => {
    const gateway = await gatewayAnswering(json(200, { candidates: [] }));
    try {
      expect(await antigravityAcp.verifySignIn!(check(gateway.env))).toEqual(
        readiness(
          'authenticated',
          "Signed in to Antigravity on Switch's gateway: gemini-3.1-flash-lite answered."
        )
      );
      expect(gateway.seen).toHaveLength(1);
      expect(gateway.seen[0]!.url).toBe('/v1beta/models/gemini-3.1-flash-lite:generateContent');
      expect(gateway.seen[0]!.headers.authorization).toBe('Bearer swpg_probe-token');
      expect(JSON.parse(gateway.seen[0]!.body)).toMatchObject({
        generationConfig: { maxOutputTokens: 1 },
      });
    } finally {
      await gateway.close();
    }
  });

  it('is signed out when Vertex AI refuses the login, saying what it said', async () => {
    const gateway = await gatewayAnswering(
      json(403, {
        error: {
          code: 403,
          message: "Permission 'aiplatform.endpoints.predict' denied on resource.",
          status: 'PERMISSION_DENIED',
        },
      })
    );
    try {
      expect(await antigravityAcp.verifySignIn!(check(gateway.env))).toEqual(
        readiness(
          'unauthenticated',
          "Antigravity's login was refused on a test prompt (HTTP 403: Permission 'aiplatform.endpoints.predict' denied on resource.)."
        )
      );
    } finally {
      await gateway.close();
    }
  });

  it('cannot tell from any other answer, and says a new login would not help', async () => {
    const gateway = await gatewayAnswering(
      json(404, [{ error: { code: 404, message: 'Publisher model not found.' } }])
    );
    try {
      expect(await antigravityAcp.verifySignIn!(check(gateway.env))).toEqual(
        loginWontHelp(
          readiness(
            'unknown',
            'The model provider answered HTTP 404 to a test prompt to gemini-3.1-flash-lite (Publisher model not found.).'
          )
        )
      );
    } finally {
      await gateway.close();
    }
  });

  it('fails loud on a gateway environment with no token to call it with', async () => {
    const env = antigravityGatewayEnvironment('http://127.0.0.1:1', 'unused');
    delete env.AGY_LLM_GATEWAY_API_KEY;
    await expect(antigravityAcp.verifySignIn!(check(env))).rejects.toThrow(
      'no AGY_LLM_GATEWAY_API_KEY'
    );
  });

  it('runs no agy for it: it needs no model list', async () => {
    const exec = vi.spyOn(providerProcess, 'execProvider');
    const gateway = await gatewayAnswering(json(200, {}));
    try {
      await antigravityAcp.verifySignIn!(check(gateway.env));
      expect(exec).not.toHaveBeenCalled();
    } finally {
      await gateway.close();
    }
  });
});

describe('trying a Vertex AI login', () => {
  const vertex = { AGY_ADC_AUTH: 'true', GOOGLE_CLOUD_PROJECT: 'p' };
  const check = (env: Record<string, string>, binaryPath = 'agy') => ({
    binaryPath,
    cwd: '/work',
    env,
  });

  it('lists agy’s models through the relay a session gets', async () => {
    const exec = vi.spyOn(providerProcess, 'execProvider').mockResolvedValue({
      stdout:
        'gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\ngemini-4-neon-high\tGemini 4 Neon (High)\n',
      stderr: 'Fetching available models...\n',
    });
    expect(await antigravityAcp.verifySignIn!(check(vertex))).toEqual(
      readiness('authenticated', 'Signed in to Antigravity through Vertex AI, with 2 models.')
    );
    expect(exec).toHaveBeenCalledWith(
      'agy',
      ['models'],
      expect.objectContaining({
        cwd: '/work',
        env: expect.objectContaining({
          ...vertex,
          BAICODE_MANAGEMENT_ENDPOINT_URL: expect.stringMatching(/^http:\/\/127\.0\.0\.1:\d+$/),
        }),
      })
    );
  });

  it('says agy runs on its built-in model list when Google refused the live one', async () => {
    let reportRefusal = () => {};
    const close = vi.fn(async () => {});
    vi.spyOn(catalogRelay, 'startModelCatalogRelay').mockImplementation(async (options) => {
      reportRefusal = options.onRefused;
      return { url: 'http://127.0.0.1:1', close };
    });
    vi.spyOn(providerProcess, 'execProvider').mockImplementation(async () => {
      reportRefusal();
      return { stdout: 'gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\n', stderr: '' };
    });
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { message, status } = (await antigravityAcp.verifySignIn!(check(vertex)))!;
    expect(status).toBe('authenticated');
    expect(message).toContain('with 1 model.');
    expect(message).toContain('agy uses the one built into it');
    expect(message).toContain('roles/serviceusage.serviceUsageConsumer');
    expect(warn).not.toHaveBeenCalled();
    expect(close).toHaveBeenCalledOnce();
  });

  it('keeps its answer when the relay fails to close', async () => {
    vi.spyOn(catalogRelay, 'startModelCatalogRelay').mockResolvedValue({
      url: 'http://127.0.0.1:1',
      close: async () => {
        throw new Error('close failed');
      },
    });
    vi.spyOn(providerProcess, 'execProvider').mockResolvedValue({
      stdout: 'gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\n',
      stderr: '',
    });
    expect(await antigravityAcp.verifySignIn!(check(vertex))).toEqual(
      readiness('authenticated', 'Signed in to Antigravity through Vertex AI, with 1 model.')
    );
  });

  it('says what to do when agy still gets no model list', async () => {
    vi.spyOn(providerProcess, 'execProvider').mockRejectedValue(
      Object.assign(new Error('Command failed: agy models'), {
        stderr: 'Fetching available models...\nError: timed out waiting for available models\n',
      })
    );
    expect(await antigravityAcp.verifySignIn!(check(vertex))).toEqual(
      loginWontHelp(
        readiness(
          'unknown',
          `agy could not list its models with the Vertex AI login (Error: timed out waiting for available models). ${ANTIGRAVITY_VERTEX_NO_MODELS}`
        )
      )
    );
  });

  it('says the login was not accepted when Google turns its credentials down, as agy 1.5.30 says', async () => {
    vi.spyOn(providerProcess, 'execProvider').mockRejectedValue(
      Object.assign(new Error('Command failed: agy models'), {
        stderr:
          'Fetching available models...\nError: Please sign in to view available models. Launch the CLI without arguments to sign in.\n',
      })
    );
    expect(await antigravityAcp.verifySignIn!(check(vertex))).toEqual(
      readiness(
        'unauthenticated',
        "agy could not sign in to Vertex AI with the login's Google credentials (Error: Please sign in to view available models. Launch the CLI without arguments to sign in.)."
      )
    );
  });

  it('leaves any other sign-in to the check', async () => {
    const exec = vi.spyOn(providerProcess, 'execProvider');
    expect(await antigravityAcp.verifySignIn!(check({}))).toBeNull();
    expect(
      await antigravityAcp.verifySignIn!(check(vertex, '/home/u/.local/bin/antigravity-acp'))
    ).toBeNull();
    expect(exec).not.toHaveBeenCalled();
  });
});

it('reads the error agy writes into the reply of a failed turn', async () => {
  const { antigravityFailedReply } = await import('./antigravity-adapter');
  expect(antigravityFailedReply('\n⚠ You have exhausted your quota on this model.\n')).toBe(
    'You have exhausted your quota on this model.'
  );
  expect(antigravityFailedReply('Done.\n⚠ Authentication expired. Please log back in.\n')).toBe(
    'Authentication expired. Please log back in.'
  );
  expect(antigravityFailedReply('⚠ Careful: this deletes the folder.')).toBeUndefined();
  expect(antigravityFailedReply('All done.')).toBeUndefined();
});
