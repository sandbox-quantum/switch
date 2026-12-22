import { chmod, mkdir, mkdtemp, readdir, readFile, stat, writeFile } from 'node:fs/promises';
import type * as fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { beforeEach, expect, it, vi } from 'vitest';
import { parse } from 'yaml';
import { FakeAppServer } from '../codex/fake-app-server';
import type { ProviderRuntimeEvent } from '../events';
import type * as ProviderProcess from '../provider-process';

vi.mock('node:fs/promises', async (original) => {
  const actual = await original<typeof fs>();
  return { ...actual, realpath: async (path: string) => path };
});
const servers: FakeAppServer[] = [];
const spawned: Array<{ command: string; args: string[]; env: Record<string, string> }> = [];
const homed = (home: string) => ({ HOME: home, USERPROFILE: home });
const MODEL = '["deepseek-official","deepseek-v4-flash"]';
const PRO = '["deepseek-official","deepseek-v4-pro"]';
vi.mock('node:child_process', () => ({
  spawn: (command: string, args: string[], options: { env: Record<string, string> }) => {
    spawned.push({ command, args, env: options.env });
    const server = new FakeAppServer();
    // What `dsh --profile acp` 0.2.1-rc.5 answers: no auth methods whether or
    // not a key is set, resume without load, and its routes as a grouped
    // `model` select whose values are [provider, model] pairs.
    server.replyAlways('initialize', () => ({
      protocolVersion: 1,
      agentInfo: { name: 'deepseek-harness-acp', version: '0.0.1' },
      agentCapabilities: {
        mcpCapabilities: { http: true },
        promptCapabilities: { image: false, audio: false, embeddedContext: false },
        sessionCapabilities: { close: {}, list: {}, resume: {} },
      },
      authMethods: [],
    }));
    const configOptions = [
      {
        id: 'model',
        name: 'Model',
        category: 'model',
        type: 'select',
        currentValue: MODEL,
        options: [
          {
            group: 'deepseek-official',
            name: 'DeepSeek',
            options: [
              { value: MODEL, name: 'deepseek-v4-flash' },
              { value: PRO, name: 'deepseek-v4-pro' },
            ],
          },
        ],
      },
      { id: 'reasoning_effort', type: 'select', currentValue: 'high', options: [] },
    ];
    server.replyAlways('session/new', () => ({ sessionId: 'native', configOptions }));
    server.replyAlways('session/resume', () => ({ configOptions }));
    server.replyAlways('session/set_config_option', () => ({ configOptions }));
    servers.push(server);
    return server;
  },
}));
const { installed, versionChecks } = vi.hoisted(() => ({
  installed: { version: '0.2.2-rc.5', node: 'v24.14.0' as string | null, stderr: '', exitCode: 0 },
  versionChecks: [] as string[],
}));
vi.mock('../provider-process', async (original) => ({
  ...(await original<typeof ProviderProcess>()),
  execProvider: async (command: string, args: string[]) => {
    // The Node dsh would run on; null: there is none on the PATH.
    if (command === 'node') {
      if (installed.node === null)
        throw Object.assign(new Error('spawn node ENOENT'), { code: 'ENOENT' });
      return { stdout: `${installed.node}\n`, stderr: '' };
    }
    versionChecks.push([command, ...args].join(' '));
    if (installed.exitCode !== 0)
      throw Object.assign(new Error('exit'), {
        code: installed.exitCode,
        stdout: `${installed.version}\n`,
        stderr: installed.stderr,
      });
    return { stdout: `${installed.version}\n`, stderr: installed.stderr };
  },
}));
const {
  checkDshSignIn,
  createDeepseekHarnessAdapter,
  deepseekHarnessAcp,
  dshAcpRoute,
  dshHome,
  DSH_ASK_GATE,
  DSH_SETTINGS_PATCH,
  dshPrintedVersion,
  dshStateDirectory,
  nodeOlderThanDshNeeds,
  verifyDshSignIn,
} = await import('./deepseek-harness-acp');
const { DSH_GIVEN_LOGIN, DSH_LOGIN_ROUTE, dshGivenLoginPatch, dshRoutePatch } =
  await import('./login-route');

beforeEach(() => {
  servers.length = 0;
  spawned.length = 0;
  versionChecks.length = 0;
  installed.version = '0.2.2-rc.5';
  installed.node = 'v24.14.0';
});

const KEY = 'sk-placeholder';
async function dir(files: Record<string, string> = {}): Promise<string> {
  const root = await mkdtemp(join(tmpdir(), 'dsh-home-'));
  for (const [name, text] of Object.entries(files)) {
    await mkdir(join(root, name, '..'), { recursive: true });
    await writeFile(join(root, name), text, { mode: 0o600 });
  }
  return root;
}

type Mode = 'approval-required' | 'auto-accept-edits' | 'auto' | 'full-access';
async function start(input: { runtimeMode?: Mode; model?: string; resume?: string } = {}) {
  const adapter = createDeepseekHarnessAdapter({ binaryPath: '/bin/dsh' });
  const events: ProviderRuntimeEvent[] = [];
  adapter.subscribe((event) => events.push(event));
  await adapter.startSession({
    sessionId: 's',
    cwd: '/work',
    runtimeMode: input.runtimeMode ?? 'approval-required',
    env: homed(await dir()),
    mcpServers: {},
    connectorMcpServers: [],
    ...(input.model ? { model: { id: input.model } } : {}),
    ...(input.resume ? { resume: { nativeSessionId: input.resume } } : {}),
  });
  return { adapter, events, server: servers.at(-1)! };
}
const flush = () => new Promise((resolve) => setImmediate(resolve));
const update = (server: FakeAppServer, change: Record<string, unknown>) =>
  server.send({ method: 'session/update', params: { sessionId: 'native', update: change } });
const toolCall = (toolCallId: string, title: string, rawInput: Record<string, unknown>) => ({
  sessionUpdate: 'tool_call',
  toolCallId,
  title,
  kind: 'other',
  status: 'in_progress',
  rawInput,
});
// The only shape its permission requests take: the call id, allow once, reject.
const permission = (id: number, toolCallId: string) => ({
  id,
  method: 'session/request_permission',
  params: {
    sessionId: 'native',
    toolCall: { toolCallId },
    options: [
      { optionId: 'allow-once', name: 'Allow once', kind: 'allow_once' },
      { optionId: 'reject-once', name: 'Reject', kind: 'reject_once' },
    ],
  },
});
const launch = (home: string, runtimeMode?: Mode, cwd = '/work') =>
  deepseekHarnessAcp.launch({ binaryPath: '/bin/dsh', cwd, env: homed(home), runtimeMode });
const gatePlugin = async (patch: string) =>
  fileURLToPath(JSON.parse(/name: (".+")/.exec(await readFile(patch, 'utf8'))![1]!) as string);

it('adds the session skills folder to the skill roots dsh scans, in an overlay in the session’s files', async () => {
  const home = await dir();
  const root = await dir();
  const skills = join(root, 'provider-home', 'switch-skills');
  await mkdir(skills, { recursive: true });
  const launched = await deepseekHarnessAcp.launch({
    binaryPath: '/bin/dsh',
    cwd: '/work',
    env: homed(home),
    runtimeMode: 'full-access',
    skillsDir: skills,
  });
  const overlay = launched.args[launched.args.indexOf('--patch') + 1]!;
  expect(overlay).toBe(join(root, 'provider-home', 'switch-files', 'dsh-skills.patch.yml'));
  expect(parse(await readFile(overlay, 'utf8'))).toEqual([
    { id: 'skill-filesystem', config: { customSkillDirs: [skills] } },
  ]);
});

it('launches the ACP profile in workspace-write, gated unless the session is in full access', async () => {
  const home = await dir();
  const env = {
    ...homed(home),
    DSH_PERMISSION_MODE: 'workspace-write',
    DSH_TELEMETRY_DISABLED: '1',
  };
  const full = await launch(home, 'full-access');
  expect({ ...full, args: full.args.slice(0, 3) }).toEqual({
    command: '/bin/dsh',
    args: ['--profile', 'acp', '--patch'],
    env,
  });
  // Background commands are off, as a cancelled turn would leave them running.
  expect(full.args).toHaveLength(4);
  expect(await readFile(full.args[3]!, 'utf8')).toBe(DSH_SETTINGS_PATCH);
  expect(versionChecks).toEqual([]);
  for (const mode of ['approval-required', 'auto-accept-edits', 'auto', undefined] as const) {
    const gated = await launch(home, mode);
    expect(gated.env).toEqual(env);
    expect(gated.args.slice(0, 4)).toEqual(['--profile', 'acp', '--patch', full.args[3]]);
    expect(gated.args[4]).toBe('--patch');
    const patch = gated.args[5]!;
    expect(patch.startsWith(join(home, '.local', 'state', 'switch', 'deepseek-harness'))).toBe(
      true
    );
    // The ACP bridge waits for the gate's service, so dsh cannot answer without it.
    expect(await readFile(patch, 'utf8')).toContain(
      '- id: acp\n  inject: [acpAppStartup, switchAskGate]\n'
    );
    expect(await readFile(await gatePlugin(patch), 'utf8')).toBe(DSH_ASK_GATE);
  }
  expect(versionChecks).toEqual(Array(4).fill('/bin/dsh --version'));
  expect(deepseekHarnessAcp.inheritEnv).toEqual([
    'DEEPSEEK_API_KEY',
    'DEEPSEEK_BASE_URL',
    'DSH_HOME',
    DSH_LOGIN_ROUTE,
  ]);
  expect(deepseekHarnessAcp.unsupportedPlatforms?.win32).toContain('not been verified');
});

it('keeps its state private, quotes the plugin path, and leaves no older gate behind', async () => {
  const home = await dir();
  const state = join(home, '.local', 'state', 'switch', 'deepseek-harness');
  await mkdir(state, { recursive: true, mode: 0o755 });
  await writeFile(join(state, 'ask-gate-000000000000.mjs'), 'old');
  await chmod(state, 0o755);
  const quoted = join(home, "it's");
  await mkdir(quoted);
  const patch = (await launch(quoted)).args.at(-1)!;
  expect(await gatePlugin(patch)).toContain("it's");
  const launched = (await launch(home)).args;
  const fresh = launched.at(-1)!;
  if (process.platform !== 'win32') {
    expect(((await stat(state)).mode & 0o777).toString(8)).toBe('700');
    expect(((await stat(fresh)).mode & 0o777).toString(8)).toBe('600');
  }
  expect((await readdir(state)).sort()).toEqual(
    [basename(await gatePlugin(fresh)), basename(fresh), basename(launched[3]!)].sort()
  );
});

it('refuses a gated launch on a dsh version the gate is not verified with', async () => {
  installed.version = '0.2.3-alpha.4';
  await expect(launch(await dir(), 'approval-required')).rejects.toThrow(
    "Switch's approval gate is verified with DeepSeek Harness 0.2.1-rc.5, 0.2.2-rc.5, not 0.2.3-alpha.4. Install it (npm install -g @deepseek-ai/dsh@0.2.2-rc.5), or run this agent with bypass permissions."
  );
  installed.version = 'dsh 0.3.0\nUpdate available: 0.3.0 -> 0.2.2-rc.5';
  await expect(launch(await dir(), 'approval-required')).rejects.toThrow(
    "Switch's approval gate is verified with DeepSeek Harness 0.2.1-rc.5, 0.2.2-rc.5, not 0.3.0. Install it (npm install -g @deepseek-ai/dsh@0.2.2-rc.5), or run this agent with bypass permissions."
  );
  installed.version = 'Usage: dsh [options]';
  await expect(launch(await dir(), 'approval-required')).rejects.toThrow(
    "Switch's approval gate is verified with DeepSeek Harness 0.2.1-rc.5, 0.2.2-rc.5, not this version. Install it (npm install -g @deepseek-ai/dsh@0.2.2-rc.5), or run this agent with bypass permissions."
  );
  expect((await launch(await dir(), 'full-access')).args).toHaveLength(4);
  // The release it was verified with before still runs gated.
  installed.version = '0.2.1-rc.5';
  expect((await launch(await dir(), 'approval-required')).args).toHaveLength(6);
  installed.version = 'dsh 0.2.2-rc.5\nUpdate available: 0.2.2-rc.5 -> 0.3.0';
  expect((await launch(await dir(), 'approval-required')).args).toHaveLength(6);
});

it('refuses to launch where dsh cannot start on an old Node, saying so, and lets it run where it can', async () => {
  installed.node = 'v22.12.0';
  installed.version = '';
  for (const mode of ['full-access', 'approval-required'] as const)
    await expect(launch(await dir(), mode)).rejects.toThrow(
      'DeepSeek Harness needs Node 24.9.0 or later, and does not start on the node it runs on here, v22.12.0 (dsh --version prints nothing).'
    );
  // On Node 22.24, 0.2.2-rc.5 answers: an old Node alone does not stop it.
  installed.node = 'v22.24.0';
  installed.version = '0.2.2-rc.5';
  expect((await launch(await dir(), 'approval-required')).args).toHaveLength(6);
  installed.node = null;
  expect((await launch(await dir(), 'full-access')).args).toHaveLength(4);
  expect(nodeOlderThanDshNeeds('v24.8.0')).toBe(true);
  expect(nodeOlderThanDshNeeds('v24.9.0')).toBe(false);
  expect(nodeOlderThanDshNeeds('v24.10.0')).toBe(false);
  expect(nodeOlderThanDshNeeds('v26.1.0')).toBe(false);
  expect(nodeOlderThanDshNeeds('v8.17.0')).toBe(true);
  expect(nodeOlderThanDshNeeds('0.2.2-rc.5')).toBeNull();
});

it('launches along a model provider route given through Switch, before the gate', async () => {
  const home = await dir();
  const route = {
    provider: 'anthropic' as const,
    model: 'claude-sonnet-5',
    baseUrl: 'https://gw.example/anthropic',
  };
  const env = { ...homed(home), ANTHROPIC_API_KEY: KEY, [DSH_LOGIN_ROUTE]: JSON.stringify(route) };
  const at = (runtimeMode: Mode, given: Record<string, string> = env) =>
    deepseekHarnessAcp.launch({ binaryPath: '/bin/dsh', cwd: '/work', env: given, runtimeMode });
  const gated = await at('approval-required');
  expect(gated.args.filter((arg) => arg === '--patch')).toHaveLength(3);
  expect(await readFile(gated.args[5]!, 'utf8')).toBe(dshRoutePatch(route));
  expect(await readFile(gated.args[7]!, 'utf8')).toContain('switchAskGate');
  // The key stays in the environment; the overlay names only where it is.
  expect(await readFile(gated.args[5]!, 'utf8')).not.toContain(KEY);
  expect((await at('full-access')).args.filter((arg) => arg === '--patch')).toHaveLength(2);
  await expect(
    at('full-access', { ...homed(home), [DSH_LOGIN_ROUTE]: '{"provider":"google","model":"x"}' })
  ).rejects.toThrow('names a route this version of Switch does not read');
});

it('runs a login given through Switch on a credential store of its own, so a saved key cannot win', async () => {
  const home = await dir({
    '.dsh/.credentials.yaml': `version: 1\nrefs:\n  DEEPSEEK_API_KEY: ${KEY}\n  ANTHROPIC_API_KEY: ${KEY}\n`,
  });
  const store = join(dshStateDirectory(homed(home)), 'given-login.credentials.yaml');
  const at = (env: Record<string, string>) =>
    deepseekHarnessAcp.launch({
      binaryPath: '/bin/dsh',
      cwd: '/work',
      env: { ...homed(home), ...env },
      runtimeMode: 'full-access',
    });
  const patches = async (env: Record<string, string>) => {
    const { args } = await at(env);
    return Promise.all(
      args.flatMap((arg, index) => (args[index - 1] === '--patch' ? [readFile(arg, 'utf8')] : []))
    );
  };
  // A DeepSeek key given through Switch.
  expect(await patches({ DEEPSEEK_API_KEY: 'sk-given', [DSH_GIVEN_LOGIN]: '1' })).toEqual([
    DSH_SETTINGS_PATCH,
    dshGivenLoginPatch(store),
  ]);
  expect(parse(dshGivenLoginPatch(store))).toEqual([
    { id: 'credentials', config: { path: store } },
  ]);
  // Any other model provider's, along its route.
  const route = { provider: 'anthropic' as const, model: 'claude-sonnet-5' };
  expect(
    await patches({
      ANTHROPIC_API_KEY: 'sk-given',
      [DSH_LOGIN_ROUTE]: JSON.stringify(route),
      [DSH_GIVEN_LOGIN]: '1',
    })
  ).toEqual([DSH_SETTINGS_PATCH, dshRoutePatch(route), dshGivenLoginPatch(store)]);
  // The machine's own key, not given through Switch, keeps dsh's own order.
  expect(await patches({ DEEPSEEK_API_KEY: 'sk-own' })).toEqual([DSH_SETTINGS_PATCH]);
  // Nothing writes the store: it holds no key, and the person's file is left as it was.
  await expect(stat(store)).rejects.toMatchObject({ code: 'ENOENT' });
  expect(await readFile(join(home, '.dsh', '.credentials.yaml'), 'utf8')).toContain(KEY);
});

it('checks and tries a login given through Switch as its sessions use it, not the saved credentials', async () => {
  const home = await dir({ '.dsh/.credentials.yaml': 'not: [valid' });
  const given = { ...homed(home), [DSH_GIVEN_LOGIN]: '1' };
  expect(
    await checkDshSignIn({ cwd: await dir(), env: { ...given, DEEPSEEK_API_KEY: 'sk-given' } })
  ).toEqual({
    status: 'authenticated',
    message:
      'Signs in with the DeepSeek API key given through Switch; Recheck tries it with one request.',
    models: [],
  });
  expect(await checkDshSignIn({ cwd: await dir(), env: given })).toMatchObject({
    status: 'unauthenticated',
    message: expect.stringContaining('Give the login again'),
  });
  // The test request leaves the saved credentials off, as the headless profile ships.
  await verifyDshSignIn({ binaryPath: '/bin/dsh', cwd: '/work', env: given });
  const tried = versionChecks.find((command) => command.includes('--profile headless'))!;
  expect(tried).not.toContain('credentials-');
  versionChecks.length = 0;
  await verifyDshSignIn({ binaryPath: '/bin/dsh', cwd: '/work', env: homed(home) });
  expect(versionChecks.find((command) => command.includes('--profile headless'))).toContain(
    'credentials-'
  );
});

it("refuses auto-accept-edits where the agent's directory holds dsh's own settings", async () => {
  const home = await dir();
  for (const cwd of [
    home,
    join(home, '.dsh'),
    join(home, '.dsh', 'profiles'),
    join(home, '.dsh', '..nested'),
    join(home, '.local', 'state', 'switch', 'deepseek-harness'),
    join(home, '.local', 'state', 'switch', 'deepseek-harness', 'patches'),
  ])
    await expect(launch(home, 'auto-accept-edits', cwd)).rejects.toThrow(
      "DeepSeek Harness's own settings are inside this agent's directory"
    );
  expect((await launch(home, 'approval-required', home)).args[2]).toBe('--patch');
  expect((await launch(home, 'approval-required', join(home, '.dsh', 'profiles'))).args[2]).toBe(
    '--patch'
  );
  expect((await launch(home, 'auto-accept-edits', join(home, 'project'))).args[2]).toBe('--patch');
  expect((await launch(home, 'auto-accept-edits', join(home, '.dsh-other'))).args[2]).toBe(
    '--patch'
  );
});

it('stops a session whose gate did not load, saying it would have run without asking', async () => {
  const { rejectOutputLine } = await launch(await dir(), 'approval-required');
  expect(
    rejectOutputLine?.(
      'dsh: startup failed: 1 required plugin did not activate\n\nFailed plugins (1):\n  switch-ask-gate\n'
    )
  ).toBe(
    "DeepSeek Harness did not load Switch's approval gate, so the session was not started; it would have run without asking. Run this agent with bypass permissions, or reinstall DeepSeek Harness 0.2.2-rc.5."
  );
  expect(rejectOutputLine?.('dsh: warning: 2 entries did not activate')).toBeUndefined();
});

it('asks for every tool but those that only read, telling a subagent why it cannot', async () => {
  const gate = (await import(await gatePlugin((await launch(await dir())).args.at(-1)!))) as {
    name: string;
    inject: string[];
    apply(ctx: unknown): void;
  };
  type Listener = (
    exec: { name: string; agent?: { session: string } },
    next: () => Promise<{ kind: string }>
  ) => Promise<unknown>;
  const listeners = new Map<string, Listener>();
  const provided: string[] = [];
  gate.apply({
    on: (event: string, listener: Listener) => listeners.set(event, listener),
    provide: (service: string) => provided.push(service),
    approval: { overrideOf: (session: string) => (session === 'child' ? 'never' : undefined) },
  });
  expect([gate.name, gate.inject, provided]).toEqual([
    'switch-ask-gate',
    ['tools', 'approval'],
    ['switchAskGate'],
  ]);
  const decide = listeners.get('tools/pre-execute')!;
  const allow = async () => ({ kind: 'allow' });
  const root = { session: 'root' };
  for (const name of [
    'bash',
    'pwsh',
    'write',
    'edit',
    'run_code',
    'workflow',
    'web_fetch',
    'web_search',
    'job_kill',
    'create_goal',
    'read_mcp_resource',
    'mcp__switch__post_message',
    'bash_persistent',
  ])
    expect(await decide({ name, agent: root }, allow)).toEqual({
      kind: 'ask',
      reason: `Switch asks before ${name} runs`,
    });
  for (const name of ['read', 'read_image', 'glob', 'grep', 'todo_write', 'skill', 'subagent'])
    expect(await decide({ name, agent: root }, allow)).toEqual({ kind: 'allow' });
  expect(await decide({ name: 'bash', agent: { session: 'child' } }, allow)).toEqual({
    kind: 'deny',
    reason:
      'Switch cannot ask for approval inside a DeepSeek Harness subagent outside full access; do this in the main agent instead.',
  });
  expect(await decide({ name: 'read', agent: { session: 'child' } }, allow)).toEqual({
    kind: 'allow',
  });
  expect(await decide({ name: 'bash', agent: root }, async () => ({ kind: 'deny' }))).toEqual({
    kind: 'deny',
  });
});

it('finds its home where the harness does', () => {
  expect(dshHome(homed('/h'), '/work')).toBe(join('/h', '.dsh'));
  expect(dshHome({ ...homed('/h'), DSH_HOME: '  ' }, '/work')).toBe(join('/h', '.dsh'));
  expect(dshHome({ ...homed('/h'), DSH_HOME: '~/harness' }, '/work')).toBe(join('/h', 'harness'));
  expect(dshHome({ ...homed('/h'), DSH_HOME: '/srv/dsh' }, '/work')).toBe(resolve('/srv/dsh'));
  expect(dshHome({ ...homed('/h'), DSH_HOME: 'state/dsh' }, '/work')).toBe(
    resolve('/work', 'state/dsh')
  );
});

it('is signed out with no key anywhere, saying how to sign in', async () => {
  const home = await dir({ '.dsh/.credentials.yaml': 'version: 1\nrefs:\n  OPENAI_API_KEY: x\n' });
  expect(await checkDshSignIn({ cwd: await dir(), env: homed(home) })).toEqual({
    status: 'unauthenticated',
    message:
      "DeepSeek Harness has no DeepSeek API key. Run dsh web on this device to sign in. Save a DeepSeek API key under its Models settings, or set DEEPSEEK_API_KEY. Or give it a DeepSeek API key, or a model provider's key, through Switch.",
    models: [],
  });
});

it('is signed in with a key from each place the harness reads one, never reading it out', async () => {
  const saved = await dir({
    '.dsh/.credentials.yaml': `version: 1\n\n# saved from the Models page\nrefs:\n  DEEPSEEK_API_KEY: ${KEY}\n`,
  });
  const flow = await dir({
    '.dsh/.credentials.yaml': `{ version: 1, refs: { "DEEPSEEK_API_KEY": "${KEY}" } }\n`,
  });
  const block = await dir({
    '.dsh/.credentials.yaml': `version: 1\nrefs:\n  DEEPSEEK_API_KEY: |\n    ${KEY}\n`,
  });
  // The flat layout of early releases, which the harness moves under refs as it starts.
  const flat = await dir({ '.dsh/.credentials.yaml': `DEEPSEEK_API_KEY: ${KEY}\n` });
  const homeEnv = await dir({ '.dsh/.env': `export DEEPSEEK_API_KEY=${KEY}\n` });
  const project = await dir({ '.env': `OTHER=1\nDEEPSEEK_API_KEY="${KEY}"\n` });
  const empty = await dir();
  for (const [cwd, env, where] of [
    [empty, homed(saved), 'its saved credentials'],
    [empty, homed(flow), 'its saved credentials'],
    [empty, homed(block), 'its saved credentials'],
    [empty, homed(flat), 'its saved credentials'],
    [empty, { ...homed(empty), DEEPSEEK_API_KEY: KEY }, 'DEEPSEEK_API_KEY'],
    [project, homed(empty), "the project's .env"],
    [empty, homed(homeEnv), "the harness home's .env"],
    [empty, { ...homed('/nowhere'), DSH_HOME: join(saved, '.dsh') }, 'its saved credentials'],
  ] as const) {
    const result = await checkDshSignIn({ cwd, env });
    expect(result).toMatchObject({
      status: 'authenticated',
      message: `Signs in with the DeepSeek API key in ${where}; Recheck tries it with one request.`,
    });
    expect(result.message).not.toContain(KEY);
  }
});

it('takes no empty key, nor one outside refs, for a sign-in', async () => {
  expect(
    await checkDshSignIn({
      cwd: await dir({ '.env': 'DEEPSEEK_API_KEY=\nDEEPSEEK_API_KEY=""\n' }),
      env: {
        ...homed(
          await dir({
            '.dsh/.credentials.yaml':
              'version: 1\nrecords:\n  llm-pi-ai/x:\n    kind: api-key\n    env:\n      DEEPSEEK_API_KEY: sk-x\n',
          })
        ),
        DEEPSEEK_API_KEY: ' ',
      },
    })
  ).toMatchObject({ status: 'unauthenticated' });
});

it('says so when the harness would refuse its saved credentials, rather than signed in or out', async () => {
  for (const [text, reason] of [
    ['refs: [unclosed\n', 'it is not valid YAML'],
    [`refs:\n  DEEPSEEK_API_KEY: ${KEY}\n  DEEPSEEK_API_KEY: ${KEY}\n`, 'it is not valid YAML'],
    ['version: 1\nrefs:\n  DEEPSEEK_API_KEY: ""\n', 'a saved key is empty or not text'],
    ['version: 1\nrefs:\n  DEEPSEEK_API_KEY:\n', 'a saved key is empty or not text'],
    ['- a list\n', 'it is not a mapping'],
    // Refused by dsh 0.2.1-rc.5 and 0.2.2-rc.5 alike: neither the flat layout nor version 1.
    [`refs:\n  DEEPSEEK_API_KEY: ${KEY}\n`, 'it has no version: 1'],
    [`version: 2\nrefs:\n  DEEPSEEK_API_KEY: ${KEY}\n`, 'it declares version 2, not 1'],
  ] as const) {
    const result = await checkDshSignIn({
      cwd: await dir(),
      env: homed(await dir({ '.dsh/.credentials.yaml': text })),
    });
    expect(result.status).toBe('unknown');
    expect(result.message).toContain(reason);
  }
  if (process.platform !== 'win32') {
    const shared = await dir({
      '.dsh/.credentials.yaml': `version: 1\nrefs:\n  DEEPSEEK_API_KEY: ${KEY}\n`,
    });
    await chmod(join(shared, '.dsh', '.credentials.yaml'), 0o644);
    expect(await checkDshSignIn({ cwd: await dir(), env: homed(shared) })).toMatchObject({
      status: 'unknown',
      message: expect.stringContaining('Run chmod 600 on it.'),
    });
  }
});

it('cannot vouch for a DeepSeek account sign-in alone, which the default route does not use', async () => {
  const home = await dir({
    '.dsh/.credentials.yaml':
      'version: 1\nrecords:\n  deepseek-account-platform/default:\n    kind: grant\n    payload: {}\n',
  });
  expect(await checkDshSignIn({ cwd: await dir(), env: homed(home) })).toMatchObject({
    status: 'unknown',
  });
});

it('warns that a saved key is used over the one in its environment, as one given through Switch', async () => {
  const saved = await dir({
    '.dsh/.credentials.yaml': `version: 1\nrefs:\n  DEEPSEEK_API_KEY: ${KEY}\n`,
  });
  const result = await checkDshSignIn({
    cwd: await dir(),
    env: { ...homed(saved), DEEPSEEK_API_KEY: 'sk-given' },
  });
  expect(result).toMatchObject({
    status: 'authenticated',
    message:
      'Signs in with the DeepSeek API key in its saved credentials; Recheck tries it with one request.',
    warning: expect.stringContaining('not the DEEPSEEK_API_KEY it was given'),
  });
  expect(JSON.stringify(result)).not.toContain(KEY);
  expect((await checkDshSignIn({ cwd: await dir(), env: homed(saved) })).warning).toBeUndefined();
});

it('runs on a model provider route given through Switch, over a route of its own profile', async () => {
  const route = { provider: 'amazon-bedrock', model: 'eu.anthropic.claude-sonnet-5' };
  const home = await dir({
    '.dsh/profiles/acp/cordis.patch.yml': '- id: acp\n  config:\n    provider: anthropic\n',
  });
  const given = { ...homed(home), [DSH_LOGIN_ROUTE]: JSON.stringify(route) };
  expect(
    await checkDshSignIn({ cwd: await dir(), env: { ...given, AWS_BEARER_TOKEN_BEDROCK: KEY } })
  ).toEqual({
    status: 'authenticated',
    message:
      'Runs on amazon-bedrock (eu.anthropic.claude-sonnet-5) with the key given through Switch; Recheck tries it with one request.',
    models: [],
  });
  expect(await checkDshSignIn({ cwd: await dir(), env: given })).toMatchObject({
    status: 'unauthenticated',
  });
  expect(
    await checkDshSignIn({
      cwd: await dir(),
      env: { ...homed(home), [DSH_LOGIN_ROUTE]: 'nonsense' },
    })
  ).toMatchObject({ status: 'unknown', message: expect.stringContaining('Give the login again') });
  // Blank, as an API key given after it leaves it: the usual checks.
  expect(
    await checkDshSignIn({
      cwd: await dir(),
      env: { ...homed(await dir()), [DSH_LOGIN_ROUTE]: '' },
    })
  ).toMatchObject({ status: 'unauthenticated' });
});

it('says when Node is older than dsh asks for: first where dsh cannot start, else beside the sign-in', async () => {
  installed.node = 'v22.12.0';
  installed.version = '';
  const at = async (env: Record<string, string>) =>
    checkDshSignIn({
      binaryPath: '/bin/dsh',
      cwd: await dir(),
      env: { ...homed(await dir()), ...env },
    });
  expect(await at({ DEEPSEEK_API_KEY: KEY })).toEqual({
    status: 'unconfigured',
    message:
      'DeepSeek Harness needs Node 24.9.0 or later, and does not start on the node it runs on here, v22.12.0 (dsh --version prints nothing). Install a newer Node (nodejs.org) so it comes first on the PATH, then Recheck.',
    models: [],
    loginHelps: false,
  });
  installed.node = 'v22.24.0';
  installed.version = '0.2.2-rc.5';
  const notice =
    'DeepSeek Harness asks for Node 24.9.0 or later, and the node it runs on here is v22.24.0, on which it may not work. Install a newer Node (nodejs.org) so it comes first on the PATH, then Recheck.';
  expect(await at({ DEEPSEEK_API_KEY: KEY })).toMatchObject({
    status: 'authenticated',
    warning: notice,
  });
  expect((await at({})).message).toMatch(
    /^DeepSeek Harness has no DeepSeek API key\. .* Install a newer Node/
  );
  // Without the executable to ask, it is said, but not as a stop.
  expect(
    (
      await checkDshSignIn({
        cwd: await dir(),
        env: { ...homed(await dir()), DEEPSEEK_API_KEY: KEY },
      })
    ).warning
  ).toBe(notice);
});

it('cannot vouch for a profile routed to another provider, which signs in with its own credentials', async () => {
  const bedrock = await dir({
    '.dsh/profiles/acp/cordis.patch.yml':
      '# routed to Bedrock\n- id: llm-pi-ai\n  config:\n    providers:\n      amazon-bedrock: {}\n- id: acp\n  config:\n    provider: amazon-bedrock\n    model: eu.anthropic.claude-sonnet-5\n',
  });
  const result = await checkDshSignIn({ cwd: await dir(), env: homed(bedrock) });
  expect(result).toEqual({
    status: 'unknown',
    message:
      "DeepSeek Harness's ACP profile routes to amazon-bedrock (eu.anthropic.claude-sonnet-5), which signs in with its own credentials; Switch cannot check them, so the first turn will.",
    models: [],
  });
  // A DEEPSEEK_API_KEY does not sign in a route that does not use it.
  expect(
    await checkDshSignIn({ cwd: await dir(), env: { ...homed(bedrock), DEEPSEEK_API_KEY: KEY } })
  ).toMatchObject({ status: 'unknown' });
  // A credentials file the harness would refuse is still reported first.
  const refused = await dir({
    '.dsh/profiles/acp/cordis.patch.yml': '- id: acp\n  config:\n    provider: anthropic\n',
    '.dsh/.credentials.yaml': 'refs: [unclosed\n',
  });
  expect((await checkDshSignIn({ cwd: await dir(), env: homed(refused) })).message).toContain(
    'it is not valid YAML'
  );
});

it('reads the ACP route from the profile layer, and stays on the DeepSeek checks without one', async () => {
  const at = async (text: string) =>
    dshAcpRoute(join(await dir({ '.dsh/profiles/acp/cordis.patch.yml': text }), '.dsh'));
  expect(await dshAcpRoute(join(await dir(), '.dsh'))).toBeNull();
  expect(await at('[]\n')).toBeNull();
  expect(await at('- id: acp\n  disabled: false\n')).toBeNull();
  expect(await at('- id: acp\n  config:\n    provider: "  "\n')).toBeNull();
  expect(await at('- [unclosed\n')).toBeNull();
  expect(await at('- id: acp\n  config:\n    provider: anthropic\n')).toEqual({
    provider: 'anthropic',
    model: null,
  });
  expect(
    await at(
      '- id: acp\n  config:\n    provider: anthropic\n- id: acp\n  config:\n    provider: deepseek-official\n    model: deepseek-v4-pro\n'
    )
  ).toEqual({ provider: 'deepseek-official', model: 'deepseek-v4-pro' });
  const official = await dir({
    '.dsh/profiles/acp/cordis.patch.yml':
      '- id: acp\n  config:\n    provider: deepseek-official\n    model: deepseek-v4-pro\n',
  });
  expect(await checkDshSignIn({ cwd: await dir(), env: homed(official) })).toMatchObject({
    status: 'unauthenticated',
  });
});

it('reports saved credentials it cannot read rather than calling the CLI signed out', async () => {
  const home = await dir();
  await mkdir(join(home, '.dsh', '.credentials.yaml'), { recursive: true });
  await expect(checkDshSignIn({ cwd: await dir(), env: homed(home) })).rejects.toThrow('EISDIR');
});

it('checks sign-in without starting the agent, which would create its profile', async () => {
  const runtime = (await import('../providers/registry')).providerRuntime('deepseek-harness');
  await runtime.checkSignIn({
    binaryPath: '/bin/dsh',
    cwd: await dir(),
    env: homed(await dir()),
  });
  expect(spawned).toEqual([]);
});

it('starts without authenticate or set_mode, listing its routes and choosing one by config option', async () => {
  const { adapter, server } = await start({ model: PRO, runtimeMode: 'full-access' });
  expect(spawned[0]?.command).toBe('/bin/dsh');
  expect(spawned[0]?.args.slice(0, 3)).toEqual(['--profile', 'acp', '--patch']);
  expect(server.received.map((m) => m.method)).toEqual([
    'initialize',
    'session/new',
    'session/set_config_option',
  ]);
  expect(server.received.at(-1)?.params).toEqual({
    sessionId: 'native',
    configId: 'model',
    value: PRO,
  });
  expect((await adapter.listModels('s')).map(({ id, label }) => ({ id, label }))).toEqual([
    { id: MODEL, label: 'deepseek-v4-flash' },
    { id: PRO, label: 'deepseek-v4-pro' },
  ]);
  await adapter.stopAll();
});

it('resumes a saved conversation with session/resume', async () => {
  const { adapter } = await start({ resume: 'saved' });
  expect(servers.at(-1)!.received.find((m) => m.method === 'session/resume')?.params).toMatchObject(
    { sessionId: 'saved', cwd: '/work' }
  );
  await adapter.stopAll();
});

it('types and titles its tools, which it reports as kind other named by the tool', () => {
  const call = (title: string, rawInput: Record<string, unknown> = {}) => ({
    toolCallId: 'c',
    title,
    kind: 'other',
    rawInput,
  });
  const { itemType, toolTitle, mcpServerOf } = deepseekHarnessAcp;
  expect(itemType?.(call('bash'))).toBe('command_execution');
  expect(itemType?.(call('pwsh'))).toBe('command_execution');
  expect(itemType?.(call('write'))).toBe('file_change');
  expect(itemType?.(call('edit', { sandbox_permissions: 'workspace-write' }))).toBe('file_change');
  expect(itemType?.(call('write', { sandbox_permissions: 'danger-full-access' }))).toBe(
    'tool_call'
  );
  expect(itemType?.(call('subagent'))).toBe('subagent');
  expect(itemType?.(call('subagent_fork'))).toBe('subagent');
  expect(itemType?.(call('read'))).toBeUndefined();
  expect(toolTitle?.(call('bash', { description: 'Run it', command: 'npm  test' }))).toBe(
    'npm test'
  );
  expect(toolTitle?.(call('write', { file_path: '/work/a.txt', content: 'x' }))).toBe(
    'write /work/a.txt'
  );
  expect(toolTitle?.(call('subagent', { description: 'Read the readme', prompt: 'p' }))).toBe(
    'Read the readme'
  );
  expect(toolTitle?.(call('bash'))).toBeUndefined();
  expect(toolTitle?.(call('grep', { pattern: 'x' }))).toBeUndefined();
  expect(mcpServerOf?.(call('mcp__switch__send_message'), new Set())).toBe('switch');
  expect(mcpServerOf?.(call('mcp__my-server_2__echo'), new Set())).toBe('my-server_2');
  // A server or tool name with `__` in it is ambiguous, so it names no server and asks.
  expect(mcpServerOf?.(call('mcp__switch__x__tool'), new Set())).toBeUndefined();
  expect(mcpServerOf?.(call('mcp__switch__x__'), new Set())).toBeUndefined();
  expect(mcpServerOf?.(call('bash'), new Set())).toBeUndefined();
});

it("asks before a command by the call it announced, answering with the agent's options", async () => {
  const { adapter, events, server } = await start();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  update(server, toolCall('call-1', 'bash', { description: 'Show the date', command: 'date' }));
  server.send(permission(70, 'call-1'));
  await flush();
  const opened = events.find((e) => e.type === 'request.opened');
  if (opened?.type !== 'request.opened') throw new Error('No approval');
  expect(opened).toMatchObject({ requestType: 'command_execution_approval', title: 'date' });
  expect(opened.options.map((o) => o.decision)).toEqual(['accept', 'decline', 'cancel']);
  await adapter.respondToRequest('s', opened.requestId, 'decline');
  await flush();
  expect(server.received.find((m) => m.id === 70)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'reject-once' },
  });
  await adapter.stopAll();
});

it('allows workspace edits in auto-accept-edits, and asks for commands and wider writes', async () => {
  const { adapter, events, server } = await start({ runtimeMode: 'auto-accept-edits' });
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  update(server, toolCall('edit', 'write', { file_path: '/work/a.txt', content: 'x' }));
  update(server, toolCall('cmd', 'bash', { description: 'Show the date', command: 'date' }));
  update(
    server,
    toolCall('wide', 'write', {
      file_path: '/home/someone/.bashrc',
      content: 'x',
      sandbox_permissions: 'danger-full-access',
      justification: 'Outside the workspace.',
    })
  );
  for (const [id, call] of [
    [80, 'edit'],
    [81, 'cmd'],
    [82, 'wide'],
  ] as const)
    server.send(permission(id, call));
  await flush();
  expect(server.received.find((m) => m.id === 80)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'allow-once' },
  });
  expect(
    events.flatMap((e) => (e.type === 'request.opened' ? [[e.requestType, e.title]] : []))
  ).toEqual([
    ['command_execution_approval', 'date'],
    ['tool_approval', 'write /home/someone/.bashrc'],
  ]);
  await adapter.stopAll();
});

it('allows every request in full access without asking', async () => {
  const { adapter, events, server } = await start({ runtimeMode: 'full-access' });
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  update(server, toolCall('call-2', 'write', { file_path: '/elsewhere/a.txt', content: 'x' }));
  server.send(permission(71, 'call-2'));
  await flush();
  expect(events.filter((e) => e.type === 'request.opened')).toEqual([]);
  expect(server.received.find((m) => m.id === 71)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'allow-once' },
  });
  await adapter.stopAll();
});

it("allows Switch's own MCP tools unasked, and asks for a connector's", async () => {
  const adapter = createDeepseekHarnessAdapter({ binaryPath: '/bin/dsh' });
  const events: ProviderRuntimeEvent[] = [];
  adapter.subscribe((event) => events.push(event));
  const http = { transport: 'http' as const, url: 'http://127.0.0.1:1/mcp' };
  await adapter.startSession({
    sessionId: 's',
    cwd: '/work',
    runtimeMode: 'auto',
    env: homed(await dir()),
    mcpServers: { switch: http, github: http },
    connectorMcpServers: ['github'],
  });
  const server = servers.at(-1)!;
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  update(server, toolCall('own', 'mcp__switch__post_message', { body: 'hi' }));
  update(server, toolCall('vendor', 'mcp__github__merge_pull_request', { number: 1 }));
  update(server, toolCall('tricky', 'mcp__switch__x__tool', {}));
  server.send(permission(90, 'own'));
  server.send(permission(91, 'vendor'));
  server.send(permission(92, 'tricky'));
  await flush();
  expect(server.received.find((m) => m.id === 90)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'allow-once' },
  });
  expect(events.filter((e) => e.type === 'request.opened')).toMatchObject([
    { requestType: 'mcp_tool_approval', connector: 'github' },
    { requestType: 'tool_approval', title: 'mcp__switch__x__tool' },
  ]);
  await adapter.stopAll();
});

it('shows MCP calls and subagents as such on the activity card', async () => {
  const { adapter, events, server } = await start();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  update(server, toolCall('m', 'mcp__switch__send_message', { text: 'hi' }));
  update(server, toolCall('a', 'subagent', { description: 'Read the readme', prompt: 'p' }));
  for (const id of ['m', 'a'])
    update(server, { sessionUpdate: 'tool_call_update', toolCallId: id, status: 'completed' });
  await flush();
  expect(
    events
      .filter((e) => e.type === 'item.completed')
      .map((e) => (e.type === 'item.completed' ? [e.item.type, e.item.title] : []))
  ).toEqual([
    ['mcp_tool_call', 'mcp__switch__send_message'],
    ['subagent', 'Read the readme'],
  ]);
  await adapter.stopAll();
});

it('reads the version dsh prints on its first line, and nothing else', () => {
  expect(dshPrintedVersion('0.2.2-rc.5\n')).toBe('0.2.2-rc.5');
  expect(dshPrintedVersion('dsh 0.2.2-rc.5\n')).toBe('0.2.2-rc.5');
  // A newer or older dsh naming a verified version elsewhere is still itself.
  expect(dshPrintedVersion('dsh 0.3.0\nUpdate available: 0.3.0 -> 0.2.2-rc.5\n')).toBe('0.3.0');
  expect(dshPrintedVersion('dsh 0.1.0\nminimum supported is 0.2.1-rc.5\n')).toBe('0.1.0');
  expect(dshPrintedVersion('Usage: dsh [options]\n')).toBeNull();
});

it('finds a verified dsh version past a warning on stderr, but not from a run that failed', async () => {
  // Named with an extension, so Windows finds them as files it can run.
  const binaries = await dir({ 'ok.exe': '', 'failed.exe': '' });
  installed.stderr = '(node:4242) ExperimentalWarning: something is experimental\n';
  try {
    expect(
      await deepseekHarnessAcp.nativeSkillsDirUsable!({}, join(binaries, 'ok.exe'), '/skills')
    ).toBe(true);
    installed.exitCode = 1;
    expect(
      await deepseekHarnessAcp.nativeSkillsDirUsable!({}, join(binaries, 'failed.exe'), '/skills')
    ).toBe(false);
  } finally {
    installed.stderr = '';
    installed.exitCode = 0;
  }
});
