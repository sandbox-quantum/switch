import type * as fs from 'node:fs/promises';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { checkAcpSignIn } from '../acp/acp-adapter';
import type { McpServerSpec, RuntimeMode } from '../adapter';
import { FakeAppServer } from '../codex/fake-app-server';
import type { ProviderRuntimeEvent } from '../events';

vi.mock('node:fs/promises', async (original) => ({
  ...(await original<typeof fs>()),
  realpath: async (path: string) => path,
}));
const servers: FakeAppServer[] = [];
// What Hermes 1.0.0's `initialize` lists signed out; with a provider set up it
// lists that provider's id first.
const SETUP = {
  id: 'hermes-setup',
  name: 'Configure Hermes provider',
  type: 'terminal',
  args: ['--setup'],
};
const HERMES_MODES = ['default', 'accept_edits', 'dont_ask'];
const hermes = { provider: 'custom' as string | null, modes: HERMES_MODES };
vi.mock('node:child_process', () => ({
  spawn: () => {
    const server = new FakeAppServer();
    server.replyAlways('initialize', () => ({
      protocolVersion: 1,
      agentInfo: { name: 'hermes-agent', version: '1.0.0' },
      agentCapabilities: {
        loadSession: true,
        promptCapabilities: { image: true },
        sessionCapabilities: { fork: {}, list: {}, resume: {} },
      },
      authMethods: hermes.provider
        ? [{ id: hermes.provider, name: `${hermes.provider} runtime credentials` }, SETUP]
        : [SETUP],
    }));
    server.replyAlways('session/new', () => ({
      sessionId: 'native',
      modes: { currentModeId: 'default', availableModes: hermes.modes.map((id) => ({ id })) },
    }));
    server.replyAlways('session/set_mode', () => ({}));
    servers.push(server);
    return server;
  },
}));
const {
  createHermesAdapter,
  hermesAcp,
  hermesSessionMode,
  hermesMcpServer,
  hermesSignIn,
  runningHermesGateway,
} = await import('./hermes-acp');
let home: string;
beforeEach(async () => {
  servers.length = 0;
  hermes.provider = 'custom';
  hermes.modes = HERMES_MODES;
  home = await mkdtemp(join(tmpdir(), 'hermes-acp-test-'));
});
afterEach(async () => {
  for (const server of servers) server.kill();
  await rm(home, { recursive: true, force: true });
});
const httpSwitch: Record<string, McpServerSpec> = {
  switch: {
    transport: 'http',
    url: 'http://127.0.0.1:4567/mcp',
    headers: { Authorization: 'Bearer per-session' },
  },
};
async function setup(runtimeMode: RuntimeMode = 'approval-required') {
  const adapter = createHermesAdapter();
  const events: ProviderRuntimeEvent[] = [];
  adapter.subscribe((e) => events.push(e));
  await adapter.startSession({
    sessionId: 's',
    cwd: '/work',
    runtimeMode,
    env: {},
    mcpServers: httpSwitch,
    connectorMcpServers: [],
  });
  const server = servers.at(-1)!;
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  const toolCall = (toolCallId: string, update: Record<string, unknown>) =>
    server.notify('session/update', {
      sessionId: 'native',
      update: { sessionUpdate: 'tool_call', toolCallId, status: 'pending', ...update },
    });
  return { adapter, events, server, toolCall };
}
const flush = () => new Promise((resolve) => setImmediate(resolve));
const offering = (...ids: string[]) => ({ availableModes: ids.map((id) => ({ id })) });

it('answers sign-in from the provider initialize lists, never sending authenticate', async () => {
  const input = { binaryPath: 'hermes', cwd: '/work', env: { HERMES_HOME: home } };
  const signedIn = await checkAcpSignIn(hermesAcp, input);
  expect(signedIn.status).toBe('authenticated');
  expect(signedIn.message).toContain('custom');
  hermes.provider = null;
  const signedOut = await checkAcpSignIn(hermesAcp, input);
  expect(signedOut.status).toBe('unauthenticated');
  expect(signedOut.message).toContain('hermes model');
  for (const server of servers)
    expect(server.received.map((m) => m.method)).toEqual(['initialize']);
});

it("says turns run on an already running gateway's setup, which the viewer's answer may not match", async () => {
  // As Hermes 1.0.0 writes it while its gateway runs: this test's own process stands in for it.
  await writeFile(
    join(home, 'gateway.pid'),
    JSON.stringify({ pid: process.pid, kind: 'hermes-gateway', start_time: 1 })
  );
  const input = { binaryPath: 'hermes', cwd: '/work', env: { HERMES_HOME: home } };
  const signedIn = await checkAcpSignIn(hermesAcp, input);
  expect(signedIn.status).toBe('authenticated');
  expect(signedIn.message).toContain(`already running (process ${process.pid})`);
  // No provider in the viewer is not a sign-out while the gateway that runs turns has its own.
  hermes.provider = null;
  const viewerHasNone = await checkAcpSignIn(hermesAcp, input);
  expect(viewerHasNone.status).toBe('unconfirmed');
  expect(viewerHasNone.message).toContain('hermes model');
  // The check starts no gateway: it only lists the viewer's methods.
  for (const server of servers)
    expect(server.received.map((m) => m.method)).toEqual(['initialize']);
});

it('reads the running gateway from its pid record, and none from a dead or unreadable one', async () => {
  const record = join(home, 'gateway.pid');
  await expect(runningHermesGateway(home)).resolves.toBeNull();
  await writeFile(record, JSON.stringify({ pid: 4242 }));
  await expect(runningHermesGateway(home, (pid) => pid === 4242)).resolves.toBe(4242);
  await expect(runningHermesGateway(home, () => false)).resolves.toBeNull();
  await writeFile(record, '4242\n');
  await expect(runningHermesGateway(home, () => true)).resolves.toBe(4242);
  for (const unreadable of ['{', '{"pid":"x"}', '-3', '']) {
    await writeFile(record, unreadable);
    await expect(runningHermesGateway(home, () => true)).resolves.toBeNull();
  }
  const viewer = { status: 'authenticated' as const, message: 'Signed in.', models: [] };
  expect(hermesSignIn(viewer, null)).toBe(viewer);
});

it('launches `hermes acp`', async () => {
  const launch = await hermesAcp.launch({ binaryPath: 'hermes', cwd: '/work', env: { A: '1' } });
  expect(launch).toMatchObject({ command: 'hermes', args: ['acp'], env: { A: '1' } });
});

it("puts each runtime mode in Hermes' edit-approval mode, asking before edits in auto mode", () => {
  const all = offering(...HERMES_MODES);
  expect(hermesSessionMode('approval-required', all)).toBe('default');
  expect(hermesSessionMode('auto', all)).toBe('default');
  expect(hermesSessionMode('auto-accept-edits', all)).toBe('accept_edits');
  expect(hermesSessionMode('full-access', all)).toBe('dont_ask');
  // The adapter approves every request a full-access session receives.
  expect(hermesSessionMode('full-access', offering('default'))).toBeUndefined();
  expect(() => hermesSessionMode('approval-required', offering('dont_ask'))).toThrow(
    'could not be made to ask before edits'
  );
});

it('registers HTTP MCP servers, which Hermes takes without declaring, and asks before edits', async () => {
  const { server } = await setup();
  expect(server.received.slice(0, 3).map((m) => m.method)).toEqual([
    'initialize',
    'session/new',
    'session/set_mode',
  ]);
  expect(server.received[1]?.params).toMatchObject({
    mcpServers: [{ name: 'switch', type: 'http', url: 'http://127.0.0.1:4567/mcp' }],
  });
  expect(server.received[2]?.params).toEqual({ sessionId: 'native', modeId: 'default' });
});

it('places an MCP tool call on the one registered server its tool name names', () => {
  const names = new Set(['switch', 'google-workspace', 'a-b', 'a.b']);
  const serverOf = (title: string) => hermesMcpServer({ toolCallId: 'call', title }, names);
  // As Hermes 1.0.0 names a tool on a server sent in `session/new`.
  expect(serverOf('mcp__editor_switch_91b2f41f__list_rooms')).toBe('switch');
  expect(serverOf('mcp__editor_switch_91b2f41f__post_message: hello')).toBe('switch');
  expect(serverOf('mcp__editor_google_workspace_0a1b2c3d__search_drive')).toBe('google-workspace');
  // `a-b` and `a.b` both become `a_b`.
  expect(serverOf('mcp__editor_a_b_0a1b2c3d__read')).toBeUndefined();
  expect(serverOf('mcp__editor_other_0a1b2c3d__read')).toBeUndefined();
  // A server from Hermes' own config.yaml.
  expect(serverOf('mcp__switch__list_rooms')).toBeUndefined();
  expect(serverOf('terminal: echo hi')).toBeUndefined();
});

it('shows delegate_task as a subagent and MCP tools as MCP tool calls', async () => {
  const { events, toolCall } = await setup();
  toolCall('sub', { title: 'delegate_task: read README.md', kind: 'execute' });
  toolCall('mcp', { title: 'mcp__editor_switch_91b2f41f__list_rooms', kind: 'other' });
  toolCall('cmd', { title: 'terminal: echo hi', kind: 'execute' });
  await flush();
  const started = events.flatMap((e) => (e.type === 'item.started' ? [e.item] : []));
  expect(started.map((item) => [item.id, item.type])).toEqual([
    ['sub', 'subagent'],
    ['mcp', 'mcp_tool_call'],
    ['cmd', 'command_execution'],
  ]);
});

it('announces form elicitation, which Hermes asks its clarify questions through', async () => {
  const { server } = await setup();
  expect(server.received[0]?.params).toMatchObject({
    clientCapabilities: { elicitation: { form: {} } },
  });
});

it('stops a session only once its cancelled turn has ended, since the turn runs in the gateway', async () => {
  const { adapter, server } = await setup();
  const prompt = await server.waitFor('session/prompt');
  const order: string[] = [];
  server.on('message', (message: { method?: string }) => {
    if (message.method !== 'session/cancel') return;
    order.push('cancel');
    setTimeout(() => {
      order.push('answered');
      server.send({ id: prompt.id, result: { stopReason: 'cancelled' } });
    }, 20);
  });
  server.on('exit', () => order.push('stopped'));
  await adapter.stopSession('s');
  expect(order).toEqual(['cancel', 'answered', 'stopped']);
});

it("asks a person about Hermes' edit and flagged-command requests, never offering its permanent grant", async () => {
  const { events, server } = await setup();
  // What Hermes 1.0.0 sends for an edit in its `default` mode.
  server.send({
    id: 80,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: { toolCallId: 'edit-approval-1', title: 'Approve edit: notes.txt', kind: 'edit' },
      options: [
        { optionId: 'allow_once', kind: 'allow_once', name: 'Allow edit' },
        { optionId: 'deny', kind: 'reject_once', name: 'Deny' },
      ],
    },
  });
  // And for a command its patterns flag.
  server.send({
    id: 81,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: { toolCallId: 'tc-1', title: 'terminal: rm -rf build', kind: 'execute' },
      options: [
        { optionId: 'allow_once', kind: 'allow_once', name: 'Allow once' },
        { optionId: 'allow_session', kind: 'allow_always', name: 'Allow for session' },
        { optionId: 'allow_always', kind: 'allow_always', name: 'Allow always' },
        { optionId: 'deny', kind: 'reject_once', name: 'Deny' },
        { optionId: 'deny_always', kind: 'reject_always', name: 'Deny always' },
      ],
    },
  });
  await flush();
  const opened = events.flatMap((e) => (e.type === 'request.opened' ? [e] : []));
  expect(
    opened.map((request) => [request.requestType, request.options.map((o) => o.label)])
  ).toEqual([
    ['file_change_approval', ['Allow edit', 'Deny', 'Cancel']],
    ['command_execution_approval', ['Allow once', 'Allow for session', 'Deny', 'Cancel']],
  ]);
});
