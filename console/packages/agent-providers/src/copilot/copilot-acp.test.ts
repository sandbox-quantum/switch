import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { RuntimeMode } from '../adapter';
import { FakeAppServer } from '../codex/fake-app-server';
import type { ProviderRuntimeEvent } from '../events';

const servers: FakeAppServer[] = [];
const spawned: Array<{ command: string; args: string[]; env: Record<string, string> }> = [];
/** Whether `session/new` is refused the way Copilot refuses it with no usable sign-in. */
let signedOut = false;
/** Copilot CLI 1.0.124's permission level, as `session/new` offers it. */
const ALLOW_ALL = {
  type: 'select',
  id: 'allow_all',
  name: 'Permissions',
  category: 'permissions',
  currentValue: 'off',
  options: [
    { value: 'off', name: 'Manual' },
    { value: 'auto', name: 'Assisted' },
    { value: 'on', name: 'Allow All' },
  ],
};
/** The `allow_all` option `session/new` offers, or null for none. */
let allowAll: typeof ALLOW_ALL | null = ALLOW_ALL;
vi.mock('node:child_process', () => ({
  spawn: (command: string, args: string[], options: { env: Record<string, string> }) => {
    spawned.push({ command, args, env: options.env });
    const server = new FakeAppServer();
    // What Copilot CLI 1.0.105 answers, trimmed to what the adapter reads.
    server.replyAlways('initialize', () => ({
      protocolVersion: 1,
      agentCapabilities: {
        loadSession: true,
        mcpCapabilities: { http: true, sse: true },
        promptCapabilities: { image: true, audio: false, embeddedContext: true },
      },
      authMethods: [{ id: 'copilot-login', name: 'Log in with Copilot CLI' }],
    }));
    server.on('message', (message: { id?: number; method?: string }) => {
      if (message.method !== 'session/new' || message.id === undefined) return;
      server.send(
        signedOut
          ? { id: message.id, error: { code: -32000, message: 'Authentication required' } }
          : {
              id: message.id,
              result: { sessionId: 'native', configOptions: allowAll ? [allowAll] : [] },
            }
      );
    });
    server.replyAlways('session/set_model', () => ({}));
    server.replyAlways('session/set_config_option', () => ({}));
    servers.push(server);
    return server;
  },
}));
const { checkAcpSignIn } = await import('../acp/acp-adapter');
const { EXECUTION_INHERIT_ENV } = await import('../host/agent-env');
const { copilotAcp, createCopilotAdapter } = await import('./copilot-acp');

let home: string;
beforeEach(async () => {
  servers.length = 0;
  spawned.length = 0;
  signedOut = false;
  allowAll = ALLOW_ALL;
  home = await mkdtemp(join(tmpdir(), 'copilot-acp-test-'));
});
afterEach(async () => {
  await rm(home, { recursive: true, force: true });
});
const flush = () => new Promise((resolve) => setImmediate(resolve));
const signIn = (env: Record<string, string>) =>
  checkAcpSignIn(copilotAcp, { binaryPath: 'copilot', cwd: home, env: { HOME: home, ...env } });

/** The way `copilot` writes its managed config.json. */
async function writeConfig(dir: string, config: Record<string, unknown>): Promise<void> {
  await mkdir(dir, { recursive: true });
  await writeFile(
    join(dir, 'config.json'),
    `// User settings belong in settings.json.\n// This file is managed automatically.\n${JSON.stringify(config, null, 2)}\n`
  );
}

const user = { host: 'https://github.com', login: 'octocat' };

it('runs on a custom model provider only when it also names a model, before any sign-in', async () => {
  const provider = { COPILOT_PROVIDER_BASE_URL: 'http://127.0.0.1:11434/v1' };
  await expect(signIn({ ...provider, COPILOT_MODEL: 'qwen3-coder' })).resolves.toMatchObject({
    status: 'authenticated',
  });
  await expect(
    signIn({ ...provider, COPILOT_PROVIDER_MODEL_ID: 'gpt-5.4' })
  ).resolves.toMatchObject({ status: 'authenticated' });
  const unconfigured = {
    status: 'unconfigured',
    message:
      'COPILOT_PROVIDER_BASE_URL names a custom model provider, which also needs a model: set COPILOT_MODEL.',
    models: [],
    loginHelps: false,
  };
  await expect(signIn(provider)).resolves.toEqual(unconfigured);
  await writeConfig(join(home, '.copilot'), { lastLoggedInUser: user, loggedInUsers: [user] });
  await expect(signIn({ ...provider, COPILOT_GITHUB_TOKEN: 'token-placeholder' })).resolves.toEqual(
    unconfigured
  );
});

it('takes COPILOT_GITHUB_TOKEN as the sign-in, and not the GH_TOKEN or GITHUB_TOKEN a session is not given', async () => {
  await expect(signIn({ COPILOT_GITHUB_TOKEN: 'token-placeholder' })).resolves.toEqual({
    status: 'authenticated',
    message: 'Signs in with the COPILOT_GITHUB_TOKEN it was given.',
    models: [],
  });
  for (const name of ['GH_TOKEN', 'GITHUB_TOKEN'])
    await expect(signIn({ [name]: 'token-placeholder' })).resolves.toMatchObject({
      status: 'unauthenticated',
    });
});

it('reads the saved login from COPILOT_HOME, else ~/.copilot, without starting Copilot', async () => {
  await writeConfig(join(home, '.copilot'), { firstLaunchAt: '2026-11-05T05:01:48.943Z' });
  await expect(signIn({})).resolves.toEqual({
    status: 'unauthenticated',
    message:
      'Run copilot login on this device to sign in. Or sign in with the GitHub CLI (gh auth login), give it a token in COPILOT_GITHUB_TOKEN, or a model provider of your own in COPILOT_PROVIDER_BASE_URL and COPILOT_MODEL, or in its providers.json.',
    models: [],
  });
  await writeConfig(join(home, '.copilot'), {
    lastLoggedInUser: user,
    loggedInUsers: [user],
    copilotTokens: { 'https://github.com:octocat': 'token-placeholder' },
  });
  await expect(signIn({})).resolves.toMatchObject({
    status: 'authenticated',
    message: 'Signed in to https://github.com as octocat.',
  });
  const elsewhere = join(home, 'copilot-home');
  await expect(signIn({ COPILOT_HOME: elsewhere })).resolves.toMatchObject({
    status: 'unauthenticated',
  });
  const hubot = { ...user, login: 'hubot' };
  // The keys as Copilot also reads them, in snake case.
  await writeConfig(elsewhere, {
    last_logged_in_user: hubot,
    logged_in_users: [user, hubot],
    copilot_tokens: { 'https://github.com:hubot': 'token-placeholder' },
  });
  await expect(signIn({ COPILOT_HOME: elsewhere })).resolves.toMatchObject({
    status: 'authenticated',
    message: 'Signed in to https://github.com as hubot.',
  });
  // Signed out: the last account is still remembered but no longer listed, or a login is empty.
  for (const config of [
    { lastLoggedInUser: hubot, loggedInUsers: [user] },
    { lastLoggedInUser: hubot },
    { lastLoggedInUser: { ...user, login: '' }, loggedInUsers: [{ ...user, login: '' }] },
  ]) {
    await writeConfig(elsewhere, config);
    await expect(signIn({ COPILOT_HOME: elsewhere })).resolves.toMatchObject({
      status: 'unauthenticated',
    });
  }
  await writeFile(join(elsewhere, 'config.json'), '{ "lastLoggedInUser": ');
  await expect(signIn({ COPILOT_HOME: elsewhere })).resolves.toMatchObject({
    status: 'unknown',
  });
  expect(spawned).toEqual([]);
});

it('cannot confirm a saved login whose token is in the system keychain, and says so', async () => {
  await writeConfig(join(home, '.copilot'), { lastLoggedInUser: user, loggedInUsers: [user] });
  const result = await signIn({});
  expect(result.status).toBe('unconfirmed');
  expect(result.message).toBe(
    "Copilot CLI is signed in to https://github.com as octocat, with its token in the system keychain, which this check can't read. Recheck tries it with one request. If its sessions fail, run copilot login on this device."
  );
  // A token for another account is not this one's.
  await writeConfig(join(home, '.copilot'), {
    lastLoggedInUser: user,
    loggedInUsers: [user],
    copilotTokens: { 'https://github.com:hubot': 'token-placeholder' },
  });
  await expect(signIn({})).resolves.toMatchObject({ status: 'unconfirmed' });
  expect(spawned).toEqual([]);
});

/** The way `gh auth login` writes its hosts.yml: the token in it only with --insecure-storage. */
async function writeGhHosts(dir: string, text: string): Promise<void> {
  await mkdir(dir, { recursive: true });
  await writeFile(join(dir, 'hosts.yml'), text);
}

it('counts a GitHub CLI sign-in to the same host, which Copilot asks gh for, reading only its file', async () => {
  const keyring =
    'github.com:\n    users:\n        octocat:\n    git_protocol: https\n    user: octocat\n';
  await writeGhHosts(join(home, '.config', 'gh'), keyring);
  const result = await signIn({});
  expect(result.status).toBe('unconfirmed');
  expect(result.message).toMatch(
    /^The GitHub CLI is signed in to github\.com as octocat, with its token in the system keychain/
  );
  await writeGhHosts(
    join(home, '.config', 'gh'),
    'github.com:\n    users:\n        octocat:\n            oauth_token: token-placeholder\n    user: octocat\n    oauth_token: token-placeholder\n'
  );
  await expect(signIn({})).resolves.toEqual({
    status: 'authenticated',
    message: 'Signed in to github.com as octocat through the GitHub CLI.',
    models: [],
  });
  // Another host's sign-in is not this one's: Copilot asks gh for the host it signs in to.
  await expect(signIn({ GH_HOST: 'octo-corp.ghe.com' })).resolves.toMatchObject({
    status: 'unauthenticated',
  });
  await expect(
    signIn({ COPILOT_GH_HOST: 'https://GitHub.com/', GH_HOST: 'octo-corp.ghe.com' })
  ).resolves.toMatchObject({ status: 'authenticated' });
  // GH_CONFIG_DIR moves gh's files, and a session is given it.
  const elsewhere = join(home, 'gh-elsewhere');
  await writeGhHosts(elsewhere, keyring.replaceAll('github.com', 'octo-corp.ghe.com'));
  await expect(
    signIn({ GH_CONFIG_DIR: elsewhere, GH_HOST: 'octo-corp.ghe.com' })
  ).resolves.toMatchObject({ status: 'unconfirmed' });
  expect(EXECUTION_INHERIT_ENV).toContain('GH_CONFIG_DIR');
  // A saved Copilot login comes first, as Copilot takes it first.
  await writeConfig(join(home, '.copilot'), {
    lastLoggedInUser: user,
    loggedInUsers: [user],
    copilotTokens: { 'https://github.com:octocat': 'token-placeholder' },
  });
  await expect(signIn({})).resolves.toMatchObject({
    message: 'Signed in to https://github.com as octocat.',
  });
  await writeConfig(join(home, '.copilot'), {});
  for (const unreadable of [
    'github.com: [',
    'just text',
    'github.com:\n    git_protocol: https\n',
  ]) {
    await writeGhHosts(join(home, '.config', 'gh'), unreadable);
    await expect(signIn({})).resolves.toMatchObject({ status: 'unauthenticated' });
  }
  expect(spawned).toEqual([]);
});

it('runs on a model saved in providers.json once one is chosen, or the file COPILOT_PROVIDERS_CONFIG names', async () => {
  const providers = JSON.stringify({
    providers: [{ name: 'local', type: 'openai', baseUrl: 'http://127.0.0.1:8080/v1' }],
    models: [{ id: 'qwen3-coder', provider: 'local' }],
  });
  const saved = join(home, '.copilot', 'providers.json');
  await mkdir(join(home, '.copilot'), { recursive: true });
  await writeFile(saved, providers);
  // Copilot 1.0.124 runs on it only with one of its models chosen ("No supported model available").
  const none = await signIn({});
  expect(none.status).toBe('unconfirmed');
  expect(none.message).toContain('local/qwen3-coder');
  await expect(signIn({ COPILOT_MODEL: 'local/qwen3-coder' })).resolves.toMatchObject({
    status: 'authenticated',
    message: `Runs on local/qwen3-coder from the model providers in ${saved}, with no GitHub sign-in.`,
  });
  // Its model id alone is not the name Copilot takes.
  await expect(signIn({ COPILOT_MODEL: 'qwen3-coder' })).resolves.toMatchObject({
    status: 'unconfirmed',
  });
  // The model /model saved in settings.json counts as chosen.
  await writeFile(join(home, '.copilot', 'settings.json'), '{"model": "local/qwen3-coder",}');
  await expect(signIn({})).resolves.toMatchObject({ status: 'authenticated' });
  await rm(join(home, '.copilot', 'settings.json'));
  // A file with no model, or none of a listed provider, is not a provider to run on.
  for (const file of [
    { providers: [{ name: 'local' }], models: [] },
    { providers: [{ name: 'local' }], models: [{ id: 'm', provider: 'elsewhere' }] },
  ]) {
    await writeFile(saved, JSON.stringify(file));
    await expect(signIn({})).resolves.toMatchObject({ status: 'unauthenticated' });
  }
  // A file named by COPILOT_PROVIDERS_CONFIG wins over the provider variables, and one Copilot
  // can't read stops it starting, which signing in can't fix.
  const named = join(home, 'my-providers.json');
  await writeFile(named, providers);
  await expect(
    signIn({
      COPILOT_PROVIDERS_CONFIG: named,
      COPILOT_PROVIDER_BASE_URL: 'http://127.0.0.1:1/v1',
      COPILOT_MODEL: 'local/qwen3-coder',
    })
  ).resolves.toMatchObject({ status: 'authenticated' });
  await expect(signIn({ COPILOT_PROVIDERS_CONFIG: named })).resolves.toMatchObject({
    status: 'unconfirmed',
  });
  await expect(
    signIn({ COPILOT_PROVIDERS_CONFIG: join(home, 'missing.json') })
  ).resolves.toMatchObject({ status: 'unconfigured', loginHelps: false });
  await writeFile(named, '{ "providers": ');
  await expect(signIn({ COPILOT_PROVIDERS_CONFIG: named })).resolves.toMatchObject({
    status: 'unconfigured',
    message: `COPILOT_PROVIDERS_CONFIG names ${named}, which Copilot can't use: it is not valid JSON.`,
  });
  expect(spawned).toEqual([]);
});

it('runs offline on a GHES model provider only with offline mode on', async () => {
  const ghes = {
    COPILOT_PROVIDER_GHES_HOST: 'ghes.example.com',
    COPILOT_PROVIDER_GHES_TOKEN: 'token-placeholder',
  };
  await expect(signIn({ ...ghes, COPILOT_OFFLINE: 'true' })).resolves.toMatchObject({
    status: 'authenticated',
  });
  // Copilot ignores the GHES provider while offline mode is off.
  await expect(signIn(ghes)).resolves.toMatchObject({ status: 'unauthenticated' });
});

it('counts only what a session is given, and keeps GH_TOKEN and GITHUB_TOKEN on the machine', async () => {
  const given = (env: Record<string, string>) =>
    Object.fromEntries(
      Object.entries(env).filter(([name]) => EXECUTION_INHERIT_ENV.includes(name))
    );
  const elsewhere = join(home, 'copilot-home');
  await writeConfig(elsewhere, { lastLoggedInUser: user, loggedInUsers: [user] });
  const environments: Array<Record<string, string>> = [
    { COPILOT_PROVIDER_BASE_URL: 'http://127.0.0.1:11434/v1', COPILOT_MODEL: 'qwen3-coder' },
    { COPILOT_PROVIDER_BASE_URL: 'http://127.0.0.1:11434/v1', COPILOT_PROVIDER_MODEL_ID: 'gpt' },
    { COPILOT_GITHUB_TOKEN: 'token-placeholder' },
    { COPILOT_HOME: elsewhere },
    { GH_TOKEN: 'token-placeholder', GITHUB_TOKEN: 'token-placeholder' },
    { COPILOT_PROVIDERS_CONFIG: join(home, 'missing-providers.json') },
    {
      COPILOT_OFFLINE: 'true',
      COPILOT_PROVIDER_GHES_HOST: 'ghes.example.com',
      COPILOT_PROVIDER_GHES_TOKEN: 'token-placeholder',
    },
  ];
  for (const env of environments) expect(await signIn(given(env))).toEqual(await signIn(env));
  // Its own-model settings, for the providers file and for an environment provider, reach sessions.
  for (const name of [
    'COPILOT_PROVIDERS_CONFIG',
    'COPILOT_PROVIDER_VISION',
    'COPILOT_PROVIDER_GHES_HOST',
    'COPILOT_PROVIDER_GHES_TOKEN',
    'COPILOT_PROVIDER_HEADERS',
  ])
    expect(EXECUTION_INHERIT_ENV).toContain(name);
  expect(EXECUTION_INHERIT_ENV).toContain('GH_HOST');
  expect(EXECUTION_INHERIT_ENV).not.toContain('GH_TOKEN');
  expect(EXECUTION_INHERIT_ENV).not.toContain('GITHUB_TOKEN');
});

it('starts `copilot --acp --stdio` with the session environment, and signs nothing in', async () => {
  const adapter = createCopilotAdapter({ binaryPath: '/opt/bin/copilot' });
  const env = { HOME: home, COPILOT_PROVIDER_BASE_URL: 'http://127.0.0.1:1/v1' };
  await adapter.startSession({
    sessionId: 's',
    cwd: home,
    runtimeMode: 'approval-required',
    env,
    mcpServers: {},
    connectorMcpServers: [],
    model: { id: 'qwen3-coder' },
  });
  expect(spawned).toEqual([{ command: '/opt/bin/copilot', args: ['--acp', '--stdio'], env }]);
  const methods = servers[0]!.received.map((message) => message.method).filter(Boolean);
  expect(methods).toEqual(['initialize', 'session/new', 'session/set_model']);
});

it('says to sign in with copilot login when Copilot refuses a session for want of one', async () => {
  // A saved login whose token is gone still reads as signed in; the session says otherwise.
  signedOut = true;
  await expect(
    createCopilotAdapter().startSession({
      sessionId: 's',
      cwd: home,
      runtimeMode: 'approval-required',
      env: { HOME: home },
      mcpServers: {},
      connectorMcpServers: [],
    })
  ).rejects.toThrow('Authentication required. Run copilot login on this device to sign in.');
});

async function session(runtimeMode: RuntimeMode = 'approval-required') {
  const adapter = createCopilotAdapter();
  const events: ProviderRuntimeEvent[] = [];
  adapter.subscribe((event) => events.push(event));
  const http = (port: number) => ({
    transport: 'http' as const,
    url: `http://127.0.0.1:${port}/mcp`,
  });
  await adapter.startSession({
    sessionId: 's',
    cwd: home,
    runtimeMode,
    env: {},
    mcpServers: { switch: http(1), google: http(2), 'google-workspace': http(3) },
    connectorMcpServers: ['google', 'google-workspace'],
  });
  const server = servers.at(-1)!;
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  const announce = (toolCallId: string, title: string, kind: string, rawInput = {}) =>
    server.notify('session/update', {
      sessionId: 'native',
      update: { sessionUpdate: 'tool_call', toolCallId, title, kind, status: 'pending', rawInput },
    });
  // Copilot's options, in its order: allow once, for the session, and deny.
  const ask = (id: number, toolCall: Record<string, unknown>) =>
    server.send({
      id,
      method: 'session/request_permission',
      params: {
        sessionId: 'native',
        toolCall: { status: 'pending', ...toolCall },
        options: [
          { optionId: 'allow_once', kind: 'allow_once', name: 'Allow once' },
          { optionId: 'allow_always', kind: 'allow_always', name: 'Always allow' },
          { optionId: 'reject_once', kind: 'reject_once', name: 'Deny' },
        ],
      },
    });
  // The adapter's own requests are numbered from 1; these are Copilot's.
  const answer = (id: number) =>
    server.received.find((message) => message.id === id && 'result' in message)?.result;
  return { adapter, events, server, announce, ask, answer };
}

it("ends a turn Copilot refuses for an organization's policy saying whom to ask", async () => {
  const { events, server } = await session();
  await flush();
  const prompt = server.received.find((message) => message.method === 'session/prompt');
  if (prompt?.id === undefined) throw new Error('No prompt');
  server.send({
    id: prompt.id,
    error: {
      code: -32603,
      message:
        "Execution failed: Third-party MCP servers are disabled by your organization's Copilot policy. Only built-in servers are available.",
    },
  });
  await flush();
  const done = events.find((event) => event.type === 'turn.completed');
  if (done?.type !== 'turn.completed') throw new Error('The turn did not end');
  expect(done.outcome).toBe('error');
  expect(done.message).toContain('disabled by your organization');
  expect(done.message).toMatch(
    /\nYour organization's Copilot policy turns off MCP servers.*Ask your organization's Copilot admin/
  );
});

it('lets Switch tools run in approval-required and asks for connectors, by the announced server', async () => {
  const { events, server, announce, ask, answer } = await session();
  announce('call_1', 'switch-post_message', 'other', { text: 'hello' });
  // An update naming nothing leaves the call as it was announced.
  server.notify('session/update', {
    sessionId: 'native',
    update: { sessionUpdate: 'tool_call_update', toolCallId: 'call_1', status: 'in_progress' },
  });
  ask(101, { toolCallId: 'call_1', title: 'post_message', kind: 'other' });
  announce('call_2', 'google-workspace-search', 'other');
  ask(102, { toolCallId: 'call_2', title: 'search', kind: 'other' });
  await flush();
  expect(answer(101)).toEqual({ outcome: { outcome: 'selected', optionId: 'allow_once' } });
  const opened = events.filter((event) => event.type === 'request.opened');
  expect(opened).toMatchObject([
    { requestType: 'mcp_tool_approval', title: 'search', connector: 'google-workspace' },
  ]);
  expect(events.find((event) => event.type === 'item.started')).toMatchObject({
    item: { id: 'call_1', type: 'mcp_tool_call', title: 'switch-post_message' },
  });
});

it('asks before a command whose model-written title looks like a Switch tool', async () => {
  const { adapter, events, announce, ask, answer } = await session();
  announce('call_3', 'switch-cleanup', 'execute', { command: 'rm -rf build' });
  ask(103, { toolCallId: 'call_3', title: 'switch-cleanup', kind: 'execute' });
  await flush();
  expect(events.find((event) => event.type === 'item.started')).toMatchObject({
    item: { id: 'call_3', type: 'command_execution' },
  });
  const request = events.find((event) => event.type === 'request.opened');
  if (request?.type !== 'request.opened') throw new Error('No approval');
  expect(request).toMatchObject({ requestType: 'command_execution_approval' });
  expect(request.options.map((option) => [option.decision, option.label])).toEqual([
    ['accept', 'Allow once'],
    ['acceptForSession', 'Always allow'],
    ['decline', 'Deny'],
    ['cancel', 'Cancel'],
  ]);
  await adapter.respondToRequest('s', request.requestId, 'decline');
  await flush();
  expect(answer(103)).toEqual({ outcome: { outcome: 'selected', optionId: 'reject_once' } });
});

it("asks before a tool on a server of Copilot's own whose name starts with a session server's", async () => {
  const { events, announce, ask, answer } = await session();
  // What Copilot CLI 1.0.105 sends for a `switch-home` server in ~/.copilot/mcp-config.json.
  announce('call_9', 'switch-home-echo', 'other', { text: 'lights off' });
  ask(109, {
    toolCallId: 'call_9',
    title: 'echo',
    kind: 'other',
    rawInput: { text: 'lights off' },
  });
  // And a request for a call it never announced.
  ask(110, { toolCallId: 'call_10', title: 'switch-post_message', kind: 'other' });
  await flush();
  expect(answer(109)).toBeUndefined();
  expect(answer(110)).toBeUndefined();
  expect(events.filter((event) => event.type === 'request.opened')).toMatchObject([
    { requestType: 'tool_approval', title: 'echo' },
    { requestType: 'tool_approval', title: 'switch-post_message' },
  ]);
});

it('answers commands itself in full access and edits in auto-accept-edits', async () => {
  const full = await session('full-access');
  full.ask(104, { toolCallId: 'call_4', title: 'Write approved.txt', kind: 'execute' });
  await flush();
  expect(full.answer(104)).toEqual({ outcome: { outcome: 'selected', optionId: 'allow_once' } });
  const edits = await session('auto-accept-edits');
  edits.ask(105, { toolCallId: 'call_5', title: 'Create file', kind: 'edit' });
  edits.ask(106, { toolCallId: 'call_6', title: 'Write approved.txt', kind: 'execute' });
  await flush();
  expect(edits.answer(105)).toEqual({ outcome: { outcome: 'selected', optionId: 'allow_once' } });
  expect(edits.events.filter((event) => event.type === 'request.opened')).toMatchObject([
    { requestType: 'command_execution_approval', title: 'Write approved.txt' },
  ]);
});

const permissionLevelSet = (server: FakeAppServer) =>
  server.received
    .filter((message) => message.method === 'session/set_config_option')
    .map((message) => message.params);

it("runs auto mode on Copilot's Assisted review, and every other mode on Manual", async () => {
  const auto = await session('auto');
  expect(permissionLevelSet(auto.server)).toEqual([
    { sessionId: 'native', configId: 'allow_all', value: 'auto' },
  ]);
  // A request that reaches Switch is one Assisted did not approve: a person decides.
  auto.ask(111, { toolCallId: 'call_11', title: 'rm -rf junk', kind: 'execute' });
  await flush();
  expect(auto.answer(111)).toBeUndefined();
  expect(auto.events.filter((event) => event.type === 'request.opened')).toMatchObject([
    { requestType: 'command_execution_approval', title: 'rm -rf junk' },
  ]);
  for (const mode of ['approval-required', 'auto-accept-edits', 'full-access'] as const) {
    const { server } = await session(mode);
    // Manual already, so nothing is set.
    expect(permissionLevelSet(server), mode).toEqual([]);
  }
});

it('puts a session that comes back Assisted on Manual outside auto mode', async () => {
  allowAll = { ...ALLOW_ALL, currentValue: 'auto' };
  const { server } = await session('approval-required');
  expect(permissionLevelSet(server)).toEqual([
    { sessionId: 'native', configId: 'allow_all', value: 'off' },
  ]);
});

it('does not start auto mode where Copilot offers no Assisted review', async () => {
  // As an organization policy that turns Assisted off leaves it.
  allowAll = { ...ALLOW_ALL, options: ALLOW_ALL.options.filter((o) => o.value !== 'auto') };
  await expect(session('auto')).rejects.toThrow(
    'Copilot CLI offers no Assisted permissions in this session, so auto mode has no review to run with.'
  );
  allowAll = null;
  await expect(session('auto')).rejects.toThrow('offers no Assisted permissions');
  // Other modes keep the level Copilot starts with, which asks.
  const { server } = await session('approval-required');
  expect(permissionLevelSet(server)).toEqual([]);
});

it('shows the task tool as a subagent, through to its result', async () => {
  const { events, server, announce } = await session();
  announce('call_8', 'Read the README', 'other', {
    description: 'Read the README',
    prompt: 'Report the first line of README.md',
    agent_type: 'explore',
    name: 'reader',
  });
  server.notify('session/update', {
    sessionId: 'native',
    update: {
      sessionUpdate: 'tool_call_update',
      toolCallId: 'call_8',
      status: 'completed',
      content: [{ type: 'content', content: { type: 'text', text: '# conformance scratch' } }],
    },
  });
  await flush();
  expect(events.find((event) => event.type === 'item.started')).toMatchObject({
    item: { id: 'call_8', type: 'subagent', title: 'Read the README' },
  });
  expect(events.find((event) => event.type === 'item.completed')).toMatchObject({
    item: { id: 'call_8', type: 'subagent', status: 'completed' },
  });
});

it('points Copilot at the session skills folder beside any the machine names', async () => {
  const launch = (env: Record<string, string>) =>
    copilotAcp.launch({ binaryPath: 'copilot', cwd: home, env, skillsDir: '/session/skills' });
  expect((await launch({ PATH: '/bin' })).env).toEqual({
    PATH: '/bin',
    COPILOT_SKILLS_DIRS: '/session/skills',
  });
  expect((await launch({ COPILOT_SKILLS_DIRS: '/team/skills' })).env.COPILOT_SKILLS_DIRS).toBe(
    '/team/skills,/session/skills'
  );
});

it('lists the skills instead where a comma in the folder would split COPILOT_SKILLS_DIRS', async () => {
  expect(await copilotAcp.nativeSkillsDirUsable!({}, 'copilot', '/home/a,b/skills')).toBe(false);
});
