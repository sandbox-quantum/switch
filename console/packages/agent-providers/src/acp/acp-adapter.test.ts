import type * as fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { beforeEach, expect, it, vi } from 'vitest';
import {
  ProviderConversationUnavailableError,
  ProviderSessionError,
  SteerNotSentError,
} from '../adapter';
import { FakeAppServer } from '../codex/fake-app-server';
import type { ProviderRuntimeEvent } from '../events';
import type { AcpCompactionProgress, AcpProviderHooks } from './hooks';

let realpathMock: ((path: string) => Promise<string>) | undefined;
let lstatMock: ((path: string) => Promise<Awaited<ReturnType<typeof fs.lstat>>>) | undefined;

vi.mock('node:fs/promises', async (original) => {
  const actual = await original<typeof fs>();
  return {
    ...actual,
    realpath: async (path: string) => (realpathMock ? realpathMock(path) : path),
    lstat: async (path: string) => (lstatMock ? lstatMock(path) : actual.lstat(path)),
    readFile: async (_path: string, encoding?: string) =>
      encoding ? 'file text' : Buffer.from('bytes'),
  };
});
const servers: FakeAppServer[] = [];
/** What the fake agent answers; each test shapes it before starting a session. */
const agent: {
  capabilities: Record<string, unknown>;
  session: Record<string, unknown>;
  /** The JSON-RPC error a resume is answered with, instead of a session. */
  resumeError: { code: number; message: string; data?: unknown } | undefined;
} = { capabilities: {}, session: {}, resumeError: undefined };
const spawned: Array<{ command: string; args: string[] }> = [];
vi.mock('node:child_process', () => ({
  spawn: (command: string, args: string[]) => {
    spawned.push({ command, args });
    const server = new FakeAppServer();
    server.replyAlways('initialize', () => ({ agentCapabilities: agent.capabilities }));
    server.replyAlways('session/new', () => ({ sessionId: 'native', ...agent.session }));
    server.on('message', (message: { id?: number; method?: string }) => {
      if (message.method !== 'session/load' && message.method !== 'session/resume') return;
      server.send(
        agent.resumeError
          ? { id: message.id, error: agent.resumeError }
          : { id: message.id, result: { sessionId: 'native', ...agent.session } }
      );
    });
    for (const method of ['session/set_mode', 'session/set_model', 'session/set_config_option'])
      server.replyAlways(method, () => ({}));
    servers.push(server);
    return server;
  },
}));
const { createAcpAdapter } = await import('./acp-adapter');
const { antigravityAcp } = await import('../antigravity/antigravity-adapter');
const { cursorAcp } = await import('../cursor/cursor-adapter');

/** The least a new ACP provider has to say about itself. */
const dummy: AcpProviderHooks = {
  provider: 'dummy',
  label: 'Dummy ACP',
  defaultBinary: 'dummy-acp',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: false,
  },
  launch: ({ binaryPath, env }) => ({ command: binaryPath, args: ['--acp'], env }),
  loginCommand: 'dummy-acp login',
};

beforeEach(() => {
  servers.length = 0;
  spawned.length = 0;
  agent.capabilities = {};
  agent.session = {};
  agent.resumeError = undefined;
  realpathMock = undefined;
  lstatMock = undefined;
});

async function start(
  hooks: AcpProviderHooks = dummy,
  input: Partial<Parameters<ReturnType<typeof createAcpAdapter>['startSession']>[0]> = {}
) {
  const adapter = createAcpAdapter(hooks, {});
  const events: ProviderRuntimeEvent[] = [];
  adapter.subscribe((event) => events.push(event));
  const session = await adapter.startSession({
    sessionId: 's',
    cwd: '/work',
    runtimeMode: 'approval-required',
    env: {},
    mcpServers: {},
    connectorMcpServers: [],
    ...input,
  });
  return { adapter, events, session, server: servers.at(-1)! };
}
const flush = () => new Promise((resolve) => setImmediate(resolve));

it('runs a provider from nothing but its launch hook, with no sign-in or mode calls', async () => {
  const { server, session } = await start();
  expect(spawned).toEqual([{ command: 'dummy-acp', args: ['--acp'] }]);
  expect(session).toEqual({ provider: 'dummy', sessionId: 's', nativeSessionId: 'native' });
  expect(server.received.map((m) => m.method)).toEqual(['initialize', 'session/new']);
});

it('resumes with session/load when the agent advertises it, and session/resume otherwise', async () => {
  agent.capabilities = { loadSession: true, sessionCapabilities: { resume: {} } };
  const loaded = await start(dummy, { resume: { nativeSessionId: 'saved' } });
  expect(loaded.server.received.find((m) => m.method === 'session/load')?.params).toMatchObject({
    sessionId: 'saved',
  });
  agent.capabilities = { sessionCapabilities: { resume: {} } };
  const resumed = await start(dummy, { resume: { nativeSessionId: 'saved' } });
  expect(resumed.server.received.some((m) => m.method === 'session/load')).toBe(false);
  expect(resumed.server.received.find((m) => m.method === 'session/resume')?.params).toMatchObject({
    sessionId: 'saved',
  });
});

it('asks for a fresh conversation when the agent cannot resume', async () => {
  await expect(start(dummy, { resume: { nativeSessionId: 'saved' } })).rejects.toBeInstanceOf(
    ProviderConversationUnavailableError
  );
});

it('offers a fresh conversation when the agent says it has no such conversation', async () => {
  agent.capabilities = { loadSession: true };
  agent.resumeError = { code: -32602, message: 'Invalid params', data: { details: 'gone' } };
  const hooks: AcpProviderHooks = {
    ...dummy,
    conversationMissing: (error) => error.code === -32602,
  };
  await expect(start(hooks, { resume: { nativeSessionId: 'saved' } })).rejects.toThrow(
    new ProviderConversationUnavailableError(
      'dummy',
      's',
      'Dummy ACP has no saved conversation saved to resume.'
    )
  );
  await expect(start(dummy, { resume: { nativeSessionId: 'saved' } })).rejects.not.toBeInstanceOf(
    ProviderConversationUnavailableError
  );
});

it('selects models through the models list when the agent offers no model config option', async () => {
  agent.session = { models: { availableModels: [{ modelId: 'fast', name: 'Fast' }] } };
  const { adapter, server } = await start();
  expect(await adapter.listModels('s')).toEqual([{ id: 'fast', label: 'Fast', options: {} }]);
  await adapter.setModel('s', { id: 'fast' });
  expect(server.received.find((m) => m.method === 'session/set_model')?.params).toEqual({
    sessionId: 'native',
    modelId: 'fast',
  });
});

it('selects models through the model config option, refusing one it does not offer', async () => {
  agent.session = {
    models: { availableModels: [{ modelId: 'ignored', name: 'Ignored' }] },
    configOptions: [{ id: 'model', type: 'select', options: [{ value: 'deep', name: 'Deep' }] }],
  };
  const { adapter, server } = await start();
  expect(await adapter.listModels('s')).toMatchObject([{ id: 'deep' }]);
  await expect(adapter.setModel('s', { id: 'ignored' })).rejects.toThrow('Unavailable model');
  await adapter.setModel('s', { id: 'deep' });
  expect(server.received.find((m) => m.method === 'session/set_config_option')?.params).toEqual({
    sessionId: 'native',
    configId: 'model',
    value: 'deep',
  });
  expect(server.received.some((m) => m.method === 'session/set_model')).toBe(false);
});

it('selects the model the launch names when the session started on another it lists none by', async () => {
  // Cline on a box's Gemini login: started on its default, gemini-2.5-flash not in its catalogue.
  const listed = {
    models: {
      availableModels: [{ modelId: 'gemini-4-neon', name: 'Gemini 4 Neon' }],
      currentModelId: 'gemini-4-neon',
    },
    configOptions: [
      {
        id: 'model',
        type: 'select',
        currentValue: 'gemini-4-neon',
        options: [{ value: 'gemini-4-neon', name: 'Gemini 4 Neon' }],
      },
    ],
  };
  const hooks: AcpProviderHooks = { ...dummy, launchModel: (env) => env.MODEL };
  agent.session = listed;
  const { server } = await start(hooks, { env: { MODEL: 'gemini-2.5-flash' } });
  expect(
    server.received.filter((m) => m.method === 'session/set_config_option').map((m) => m.params)
  ).toEqual([{ sessionId: 'native', configId: 'model', value: 'gemini-2.5-flash' }]);

  // Through the models list when the agent offers no model config option.
  agent.session = { models: listed.models };
  const fromList = await start(hooks, { env: { MODEL: 'gemini-2.5-flash' } });
  expect(fromList.server.received.find((m) => m.method === 'session/set_model')?.params).toEqual({
    sessionId: 'native',
    modelId: 'gemini-2.5-flash',
  });

  // Not when the agent lists it (it started on it, or on the model chosen since), nor over a model
  // chosen for the session, nor with none named.
  const selects = (received: { method?: string }[]) =>
    received.filter(
      (m) => m.method === 'session/set_model' || m.method === 'session/set_config_option'
    );
  agent.session = listed;
  expect(
    selects((await start(hooks, { env: { MODEL: 'gemini-4-neon' } })).server.received)
  ).toEqual([]);
  expect(selects((await start(hooks, { env: {} })).server.received)).toEqual([]);
  const chosen = await start(hooks, {
    env: { MODEL: 'gemini-2.5-flash' },
    model: { id: 'gemini-4-neon' },
  });
  expect(selects(chosen.server.received).map((m) => (m as { params?: unknown }).params)).toEqual([
    { sessionId: 'native', configId: 'model', value: 'gemini-4-neon' },
  ]);
});

it('sends attachments as the agent advertises it can take them, else as resource links', async () => {
  agent.capabilities = { promptCapabilities: { image: true } };
  const { adapter, server } = await start();
  await adapter.sendTurn({
    sessionId: 's',
    turnId: 't',
    text: 'look',
    attachments: [
      { path: '/work/shot.png', mimeType: 'image/png' },
      { path: '/work/notes.txt', mimeType: 'text/plain' },
      { path: '/work/voice.wav', mimeType: 'audio/wav' },
    ],
  });
  const prompt = (await server.waitFor('session/prompt')).params?.prompt as Array<
    Record<string, unknown>
  >;
  expect(prompt.map((block) => block.type)).toEqual([
    'text',
    'image',
    'resource_link',
    'resource_link',
  ]);
  expect(prompt[2]).toEqual({
    type: 'resource_link',
    uri: pathToFileURL('/work/notes.txt').href,
    name: 'notes.txt',
    mimeType: 'text/plain',
  });
});

it('embeds file contents when the agent takes embedded context', async () => {
  agent.capabilities = { promptCapabilities: { embeddedContext: true } };
  const { adapter, server } = await start();
  await adapter.sendTurn({
    sessionId: 's',
    turnId: 't',
    text: 'read',
    attachments: [{ path: '/work/notes.txt', mimeType: 'text/plain' }],
  });
  const prompt = (await server.waitFor('session/prompt')).params?.prompt as Array<
    Record<string, unknown>
  >;
  expect(prompt[1]).toEqual({
    type: 'resource',
    resource: {
      uri: pathToFileURL('/work/notes.txt').href,
      mimeType: 'text/plain',
      text: 'file text',
    },
  });
});

it('refuses attachments with paths outside the workspace or path traversal', async () => {
  const { adapter } = await start();
  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't',
      text: 'look',
      attachments: [{ path: '/etc/passwd', mimeType: 'image/png' }],
    })
  ).rejects.toBeInstanceOf(ProviderSessionError);

  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't',
      text: 'look',
      attachments: [{ path: '../../../../../etc/shadow', mimeType: 'text/plain' }],
    })
  ).rejects.toBeInstanceOf(ProviderSessionError);

  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't',
      text: 'look',
      attachments: [{ path: '/work/../outside.txt', mimeType: 'text/plain' }],
    })
  ).rejects.toBeInstanceOf(ProviderSessionError);

  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't',
      text: 'look',
      attachments: [{ path: 'invalid\0path.txt', mimeType: 'text/plain' }],
    })
  ).rejects.toBeInstanceOf(ProviderSessionError);
});

it('refuses attachments whose symlink target resolves outside the workspace', async () => {
  realpathMock = async (path: string) => {
    if (path === resolve('/work/symlink.txt')) return resolve('/etc/passwd');
    return path;
  };
  const { adapter } = await start();
  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't',
      text: 'read',
      attachments: [{ path: '/work/symlink.txt', mimeType: 'text/plain' }],
    })
  ).rejects.toBeInstanceOf(ProviderSessionError);
});

it('accepts relative attachment paths within workspace and resolves them against cwd', async () => {
  agent.capabilities = { promptCapabilities: { embeddedContext: true } };
  const { adapter, server } = await start();
  await adapter.sendTurn({
    sessionId: 's',
    turnId: 't',
    text: 'read',
    attachments: [{ path: 'relative/notes.txt', mimeType: 'text/plain' }],
  });
  const prompt = (await server.waitFor('session/prompt')).params?.prompt as Array<
    Record<string, unknown>
  >;
  expect(prompt[1]).toEqual({
    type: 'resource',
    resource: {
      uri: pathToFileURL('/work/relative/notes.txt').href,
      mimeType: 'text/plain',
      text: 'file text',
    },
  });
});

it('accepts staged attachments under attachmentRoot and refuses sibling files outside it', async () => {
  agent.capabilities = { promptCapabilities: { image: true } };
  const { adapter, server } = await start(dummy, {
    attachmentRoot: '/state/sdk-sessions/abc/attachments',
  });
  await adapter.sendTurn({
    sessionId: 's',
    turnId: 't1',
    text: 'look',
    attachments: [
      { path: '/state/sdk-sessions/abc/attachments/hash/image.png', mimeType: 'image/png' },
    ],
  });
  const prompt = (await server.waitFor('session/prompt')).params?.prompt as Array<
    Record<string, unknown>
  >;
  expect(prompt[1]).toEqual({
    type: 'image',
    data: Buffer.from('bytes').toString('base64'),
    mimeType: 'image/png',
  });

  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't2',
      text: 'look',
      attachments: [{ path: '/state/sdk-sessions/abc/config.json', mimeType: 'application/json' }],
    })
  ).rejects.toBeInstanceOf(ProviderSessionError);

  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't3',
      text: 'look',
      attachments: [
        {
          path: '/state/sdk-sessions/abc/attachments/../config.json',
          mimeType: 'application/json',
        },
      ],
    })
  ).rejects.toBeInstanceOf(ProviderSessionError);

  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't4',
      text: 'look',
      attachments: [
        {
          path: '/state/sdk-sessions/abc/attachments-other/image.png',
          mimeType: 'image/png',
        },
      ],
    })
  ).rejects.toBeInstanceOf(ProviderSessionError);
});

it('accepts attachment paths spelled through a symlinked workspace or not-yet-created attachmentRoot', async () => {
  agent.capabilities = { promptCapabilities: { image: true, embeddedContext: true } };
  const linkedWork = resolve('/linked-work');
  const realWork = resolve('/real-work');
  const stateSession = resolve('/linked-state/session');
  const realStateSession = resolve('/real-state/session');
  const stagedRoot = join(stateSession, 'attachments');
  const realStagedRoot = join(realStateSession, 'attachments');
  const enoent = (target: string) =>
    Object.assign(new Error(`ENOENT: ${target}`), { code: 'ENOENT' });

  let stagedCreated = false;
  realpathMock = async (path: string) => {
    const resolved = resolve(path);
    if (resolved === linkedWork) return realWork;
    if (resolved === join(linkedWork, 'notes.txt')) return join(realWork, 'notes.txt');
    if (resolved === stateSession) return realStateSession;
    if (resolved === stagedRoot) {
      if (!stagedCreated) throw enoent(resolved);
      return realStagedRoot;
    }
    if (resolved === join(stagedRoot, 'hash', 'shot.png')) {
      return join(realStagedRoot, 'hash', 'shot.png');
    }
    return resolved;
  };
  lstatMock = async (path: string) => {
    throw enoent(path);
  };

  const { adapter, server } = await start(dummy, {
    cwd: linkedWork,
    attachmentRoot: stagedRoot,
  });
  stagedCreated = true;

  await adapter.sendTurn({
    sessionId: 's',
    turnId: 't1',
    text: 'read both',
    attachments: [
      { path: join(linkedWork, 'notes.txt'), mimeType: 'text/plain' },
      { path: join(stagedRoot, 'hash', 'shot.png'), mimeType: 'image/png' },
    ],
  });
  const prompt = (await server.waitFor('session/prompt')).params?.prompt as Array<
    Record<string, unknown>
  >;
  expect(prompt[1]).toEqual({
    type: 'resource',
    resource: {
      uri: pathToFileURL(join(realWork, 'notes.txt')).href,
      mimeType: 'text/plain',
      text: 'file text',
    },
  });
  expect(prompt[2]).toEqual({
    type: 'image',
    data: Buffer.from('bytes').toString('base64'),
    mimeType: 'image/png',
  });
});

it('refuses attachments whose symlink inside attachmentRoot escapes or dangles', async () => {
  const stagedRoot = resolve('/state/attachments');
  const escaping = join(stagedRoot, 'escape.png');
  const dangling = join(stagedRoot, 'dangling.png');
  const danglingDir = join(stagedRoot, 'dangling-dir');
  const throughDanglingDir = join(danglingDir, 'file.png');
  const enoent = (target: string) =>
    Object.assign(new Error(`ENOENT: ${target}`), { code: 'ENOENT' });

  realpathMock = async (path: string) => {
    const resolved = resolve(path);
    if (resolved === escaping) return resolve('/etc/passwd');
    if (resolved === dangling || resolved === danglingDir || resolved === throughDanglingDir)
      throw enoent(resolved);
    return resolved;
  };
  lstatMock = async (path: string) => {
    const resolved = resolve(path);
    if (resolved === dangling || resolved === danglingDir)
      return {} as Awaited<ReturnType<typeof fs.lstat>>;
    throw enoent(path);
  };

  const { adapter } = await start(dummy, { attachmentRoot: stagedRoot });

  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't1',
      text: 'look',
      attachments: [{ path: escaping, mimeType: 'image/png' }],
    })
  ).rejects.toBeInstanceOf(ProviderSessionError);

  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't2',
      text: 'look',
      attachments: [{ path: dangling, mimeType: 'image/png' }],
    })
  ).rejects.toThrow(/symbolic link to nothing/);

  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't3',
      text: 'look',
      attachments: [{ path: throughDanglingDir, mimeType: 'image/png' }],
    })
  ).rejects.toThrow(/symbolic link to nothing/);
});

it('starts a tool call again under the type a later update gives it, and only then', async () => {
  const hooks: AcpProviderHooks = {
    ...dummy,
    itemType: (toolCall) => (toolCall._meta?.kind === 'agent' ? 'subagent' : undefined),
  };
  const { adapter, events, server } = await start(hooks);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  for (const update of [
    { sessionUpdate: 'tool_call', status: 'pending', title: 'Tool', kind: 'other' },
    {
      sessionUpdate: 'tool_call_update',
      status: 'in_progress',
      title: 'Agent',
      _meta: { kind: 'agent' },
    },
    { sessionUpdate: 'tool_call_update', status: 'in_progress', title: 'Agent: working' },
    { sessionUpdate: 'tool_call_update', status: 'completed' },
  ])
    server.notify('session/update', {
      sessionId: 'native',
      update: { toolCallId: 'call', ...update },
    });
  await flush();
  expect(
    events.flatMap((e) =>
      e.type.startsWith('item.') && 'item' in e && e.item.id === 'call'
        ? [`${e.type}:${e.item.type}`]
        : []
    )
  ).toEqual([
    'item.started:tool_call',
    'item.started:subagent',
    'item.updated:subagent',
    'item.completed:subagent',
  ]);
});

it('reads how full the context is from the latest usage update, and unknown before one', async () => {
  const { adapter, server } = await start(dummy);
  expect(await adapter.contextUsage('s')).toBeNull();
  server.notify('session/update', {
    sessionId: 'native',
    update: { sessionUpdate: 'usage_update', used: 53000, size: 128000 },
  });
  server.notify('session/update', {
    sessionId: 'native',
    update: { sessionUpdate: 'usage_update', used: 61000 },
  });
  await flush();
  expect(await adapter.contextUsage('s')).toEqual({ usedTokens: 61000, windowTokens: null });
});

it('auto-approves a tool the hooks place on any session-registered MCP server', async () => {
  const hooks: AcpProviderHooks = {
    ...dummy,
    mcpServerOf: (toolCall) => toolCall._meta?.server as string | undefined,
  };
  const { adapter, events, server } = await start(hooks, {
    mcpServers: { echo: { transport: 'stdio', command: 'node', args: ['echo.js'] } },
    connectorMcpServers: [],
  });
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  const options = [{ optionId: 'once', name: 'Allow once', kind: 'allow_once' }];
  for (const [id, server_] of [
    [70, 'echo'],
    [71, 'elsewhere'],
  ] as const)
    server.send({
      id,
      method: 'session/request_permission',
      params: {
        sessionId: 'native',
        toolCall: { toolCallId: `call-${id}`, _meta: { server: server_ } },
        options,
      },
    });
  await flush();
  expect(server.received.find((m) => m.id === 70)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'once' },
  });
  expect(events.filter((e) => e.type === 'request.opened')).toHaveLength(1);
});

it('allows a read of nothing but files in the session’s skills folder, and asks about any other', async () => {
  const { mkdtemp, mkdir, rm, writeFile } = await vi.importActual<typeof fs>('node:fs/promises');
  const root = await mkdtemp(join(tmpdir(), 'acp-skills-'));
  const skills = join(root, 'switch-skills');
  await mkdir(join(skills, 'zebra-facts'), { recursive: true });
  await writeFile(join(skills, 'zebra-facts', 'SKILL.md'), '# Zebras');
  await writeFile(join(root, 'secret.txt'), 'x');
  // A connector, whose tools always ask (`echo`).
  const { adapter, events, server } = await start(
    { ...dummy, mcpServerOf: (toolCall) => toolCall._meta?.server as string | undefined },
    {
      skillsDir: skills,
      mcpServers: { echo: { transport: 'stdio', command: 'node', args: ['echo.js'] } },
      connectorMcpServers: ['echo'],
    }
  );
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  const asks: Array<[number, string, string[]]> = [
    [80, 'read', [join(skills, 'zebra-facts', 'SKILL.md')]],
    [81, 'read', [join(skills, 'zebra-facts', 'SKILL.md'), join(root, 'secret.txt')]],
    [82, 'read', [join(skills, '..', 'secret.txt')]],
    [83, 'read', []],
    [84, 'edit', [join(skills, 'zebra-facts', 'SKILL.md')]],
  ];
  // Announced with a file outside the folder, then asked about with the skill alone.
  server.notify('session/update', {
    sessionId: 'native',
    update: {
      sessionUpdate: 'tool_call',
      toolCallId: 'call-85',
      kind: 'read',
      status: 'pending',
      locations: [
        { path: join(skills, 'zebra-facts', 'SKILL.md') },
        { path: join(root, 'secret.txt') },
      ],
    },
  });
  asks.push([85, 'read', [join(skills, 'zebra-facts', 'SKILL.md')]]);
  asks.push([86, 'read', [join(skills, 'zebra-facts', 'SKILL.md')]]);
  asks.push([87, 'read', [join(skills, 'zebra-facts', 'SKILL.md')]]);
  asks.push([88, 'read', [join(skills, 'zebra-facts', 'SKILL.md')]]);
  asks.push([89, 'read', [join(skills, 'zebra-facts', 'SKILL.md')]]);
  for (const [id, kind, paths] of asks)
    server.send({
      id,
      method: 'session/request_permission',
      params: {
        sessionId: 'native',
        toolCall: {
          toolCallId: `call-${id}`,
          kind,
          locations: paths.map((path) => ({ path })),
          // A path in the input the locations leave out.
          ...(id === 86 && { rawInput: { path: join(root, 'secret.txt') } }),
          // A bare file name, which the agent reads from its working directory.
          ...(id === 87 && { rawInput: { path: 'secret.txt' } }),
          // A read on a connector's MCP server.
          ...(id === 89 && { _meta: { server: 'echo' } }),
          // Every input string inside the folder, and a number.
          ...(id === 88 && {
            rawInput: { path: join(skills, 'zebra-facts', 'SKILL.md'), limit: 20 },
          }),
        },
        options: [{ optionId: 'once', name: 'Allow once', kind: 'allow_once' }],
      },
    });
  await flush();
  for (const id of [80, 88])
    expect(server.received.find((m) => m.id === id)?.result).toEqual({
      outcome: { outcome: 'selected', optionId: 'once' },
    });
  expect(events.filter((e) => e.type === 'request.opened')).toHaveLength(8);
  await rm(root, { recursive: true, force: true });
});

it('asks mcpServerOf about a request with its own call, then with the call as it was last placed', async () => {
  const asked: Array<[string | undefined, string[], string | undefined]> = [];
  const hooks: AcpProviderHooks = {
    ...dummy,
    // Copilot CLI's shape: a tool is announced as `<server>-<tool>` and
    // requested as `<tool>`, so a request is placed only when the two agree.
    mcpServerOf: (toolCall, servers, request) => {
      if (request) asked.push([toolCall.title, [...servers], request.title]);
      return [...servers].find(
        (name) =>
          toolCall.title?.startsWith(`${name}-`) &&
          (!request || toolCall.title.slice(name.length + 1) === request.title)
      );
    },
  };
  const stdio = { transport: 'stdio' as const, command: 'node', args: ['server.js'] };
  const { adapter, events, server } = await start(hooks, {
    mcpServers: { switch: stdio, acme: stdio },
    connectorMcpServers: ['acme'],
  });
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  const update = (sessionUpdate: string, toolCallId: string, title?: string) =>
    server.notify('session/update', {
      sessionId: 'native',
      update: {
        sessionUpdate,
        toolCallId,
        kind: 'other',
        status: 'pending',
        ...(title && { title }),
      },
    });
  const ask = (id: number, toolCallId: string, title: string) =>
    server.send({
      id,
      method: 'session/request_permission',
      params: {
        sessionId: 'native',
        toolCall: { toolCallId, title, kind: 'other' },
        options: [{ optionId: 'once', name: 'Allow', kind: 'allow_once' }],
      },
    });
  // Placed on Switch's server by an update, and kept through one naming nothing.
  update('tool_call', 'call-1', 'lights');
  update('tool_call_update', 'call-1', 'switch-lights');
  update('tool_call_update', 'call-1');
  ask(90, 'call-1', 'lights');
  // Announced on the connector, with a tool whose own name starts `switch-`.
  update('tool_call', 'call-2', 'acme-switch-lights');
  ask(91, 'call-2', 'switch-lights');
  await flush();
  expect(server.received.find((m) => m.id === 90)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'once' },
  });
  expect(server.received.some((m) => m.id === 91 && 'result' in m)).toBe(false);
  expect(events.filter((e) => e.type === 'request.opened')).toMatchObject([
    { requestType: 'mcp_tool_approval', connector: 'acme' },
  ]);
  expect(asked).toEqual([
    ['lights', ['switch', 'acme'], 'lights'],
    ['switch-lights', ['switch', 'acme'], 'lights'],
    ['switch-lights', ['switch', 'acme'], 'switch-lights'],
    ['acme-switch-lights', ['switch', 'acme'], 'switch-lights'],
  ]);
});

it.each([
  [
    'Cursor',
    cursorAcp.mcpServerOf,
    (server?: string) => ({ rawInput: server ? { providerIdentifier: server } : {} }),
  ],
  [
    'Antigravity',
    antigravityAcp.mcpServerOf,
    (server?: string) => ({ _meta: server ? { is_mcp_tool_call: true, mcp: { server } } : {} }),
  ],
] as const)(
  "places a %s request by the server only a later update of its call names, after the request's own",
  async (_provider, mcpServerOf, naming) => {
    const stdio = { transport: 'stdio' as const, command: 'node', args: ['server.js'] };
    const { adapter, events, server } = await start(
      { ...dummy, mcpServerOf },
      { mcpServers: { switch: stdio, gws: stdio }, connectorMcpServers: ['gws'] }
    );
    await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
    const update = (sessionUpdate: string, toolCallId: string, named?: string) =>
      server.notify('session/update', {
        sessionId: 'native',
        update: {
          sessionUpdate,
          toolCallId,
          title: 'search',
          kind: 'other',
          status: 'pending',
          ...naming(named),
        },
      });
    const ask = (id: number, toolCallId: string, named?: string) =>
      server.send({
        id,
        method: 'session/request_permission',
        params: {
          sessionId: 'native',
          toolCall: { toolCallId, title: 'search', kind: 'other', ...naming(named) },
          options: [{ optionId: 'once', name: 'Allow', kind: 'allow_once' }],
        },
      });
    // Each call is announced on no server, named by the next update, and the
    // update after that names none again.
    for (const [toolCallId, named] of [
      ['call-1', 'switch'],
      ['call-2', 'gws'],
      ['call-3', 'gws'],
    ] as const) {
      update('tool_call', toolCallId);
      update('tool_call_update', toolCallId, named);
      update('tool_call_update', toolCallId);
    }
    ask(101, 'call-1');
    ask(102, 'call-2');
    // A server the request names itself comes first, as it always has.
    ask(103, 'call-3', 'switch');
    await flush();
    const allowed = { outcome: { outcome: 'selected', optionId: 'once' } };
    expect(server.received.find((m) => m.id === 101)?.result).toEqual(allowed);
    expect(server.received.some((m) => m.id === 102 && 'result' in m)).toBe(false);
    expect(server.received.find((m) => m.id === 103)?.result).toEqual(allowed);
    expect(events.filter((e) => e.type === 'request.opened')).toMatchObject([
      { requestType: 'mcp_tool_approval', connector: 'gws' },
    ]);
  }
);

it('offers allow-for-session, maps it to the agent option, and answers decline with cancelled when no reject is offered', async () => {
  const { adapter, events, server } = await start();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  const ask = (id: number, options: Array<Record<string, string>>) =>
    server.send({
      id,
      method: 'session/request_permission',
      params: { sessionId: 'native', toolCall: { toolCallId: `t${id}`, kind: 'execute' }, options },
    });
  ask(60, [
    { optionId: 'once', name: 'Allow', kind: 'allow_once' },
    { optionId: 'always', name: 'Allow for this session', kind: 'allow_always' },
  ]);
  await flush();
  const opened = events.filter((e) => e.type === 'request.opened');
  const first = opened[0];
  if (first?.type !== 'request.opened') throw new Error('No approval');
  expect(first.requestType).toBe('command_execution_approval');
  expect(first.title).toBe('Dummy ACP needs permission');
  expect(first.options.map((o) => o.decision)).toEqual(['accept', 'acceptForSession', 'cancel']);
  await adapter.respondToRequest('s', first.requestId, 'acceptForSession');
  ask(61, [{ optionId: 'once', name: 'Allow', kind: 'allow_once' }]);
  await flush();
  const second = events.filter((e) => e.type === 'request.opened')[1];
  if (second?.type !== 'request.opened') throw new Error('No approval');
  await adapter.respondToRequest('s', second.requestId, 'decline');
  await flush();
  expect(server.received.find((m) => m.id === 60)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'always' },
  });
  expect(server.received.find((m) => m.id === 61)?.result).toEqual({
    outcome: { outcome: 'cancelled' },
  });
});

it('approves without asking in full access, approves only edits in auto-accept-edits, and asks in auto', async () => {
  for (const [runtimeMode, kind, prompted] of [
    ['full-access', 'execute', 0],
    ['auto-accept-edits', 'edit', 0],
    ['auto-accept-edits', 'execute', 1],
    ['auto', 'edit', 1],
    ['auto', 'execute', 1],
  ] as const) {
    const { adapter, events, server } = await start(dummy, { runtimeMode });
    await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
    server.send({
      id: 50,
      method: 'session/request_permission',
      params: {
        sessionId: 'native',
        toolCall: { toolCallId: 'x', kind },
        options: [{ optionId: 'once', name: 'Allow', kind: 'allow_once' }],
      },
    });
    await flush();
    expect(events.filter((e) => e.type === 'request.opened')).toHaveLength(prompted);
  }
});

const announce = (toolCallId: string, title: string, rawInput?: Record<string, unknown>) => ({
  method: 'session/update',
  params: {
    sessionId: 'native',
    update: {
      sessionUpdate: 'tool_call',
      toolCallId,
      title,
      kind: 'other',
      status: 'in_progress',
      ...(rawInput ? { rawInput } : {}),
    },
  },
});
const askFor = (id: number, toolCallId: string) => ({
  id,
  method: 'session/request_permission',
  params: {
    sessionId: 'native',
    toolCall: { toolCallId },
    options: [
      { optionId: 'once', name: 'Allow once', kind: 'allow_once' },
      { optionId: 'reject', name: 'Reject', kind: 'reject_once' },
    ],
  },
});
const typed: AcpProviderHooks = {
  ...dummy,
  itemType: (call) =>
    call.title === 'bash'
      ? 'command_execution'
      : call.title === 'write'
        ? 'file_change'
        : undefined,
};

it('describes and decides a permission request naming only its tool call by the call announced', async () => {
  const { adapter, events, server } = await start(typed);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  server.send(announce('a', 'bash'));
  server.send(askFor(90, 'a'));
  await flush();
  const opened = events.find((e) => e.type === 'request.opened');
  if (opened?.type !== 'request.opened') throw new Error('No approval');
  expect(opened.requestType).toBe('command_execution_approval');
  expect(opened.title).toBe('bash');

  for (const [title, prompted] of [
    ['write', 0],
    ['bash', 1],
  ] as const) {
    const edits = await start(typed, { runtimeMode: 'auto-accept-edits' });
    await edits.adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
    edits.server.send(announce('b', title));
    edits.server.send(askFor(91, 'b'));
    await flush();
    expect(edits.events.filter((e) => e.type === 'request.opened')).toHaveLength(prompted);
  }
});

it('titles tool calls and their approvals with the hooks, keeping the title on later updates', async () => {
  const titled: AcpProviderHooks = {
    ...typed,
    toolTitle: (call) =>
      typeof call.rawInput?.command === 'string' ? call.rawInput.command : undefined,
  };
  const { adapter, events, server } = await start(titled);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  server.send(announce('a', 'bash', { command: 'npm test' }));
  server.send(askFor(92, 'a'));
  await flush();
  expect(events.find((e) => e.type === 'request.opened')).toMatchObject({ title: 'npm test' });
  server.send({
    method: 'session/update',
    params: {
      sessionId: 'native',
      update: { sessionUpdate: 'tool_call_update', toolCallId: 'a', status: 'completed' },
    },
  });
  await flush();
  expect(events.find((e) => e.type === 'item.completed')).toMatchObject({
    item: { id: 'a', type: 'command_execution', title: 'npm test', status: 'completed' },
  });
  // An update repeating the bare tool name does not undo the hook's title.
  server.send(announce('b', 'bash', { command: 'npm run build' }));
  server.send({
    method: 'session/update',
    params: {
      sessionId: 'native',
      update: {
        sessionUpdate: 'tool_call_update',
        toolCallId: 'b',
        title: 'bash',
        status: 'completed',
      },
    },
  });
  await flush();
  expect(events.filter((e) => e.type === 'item.completed').at(-1)).toMatchObject({
    item: { id: 'b', title: 'npm run build' },
  });
});

it("keeps a permission request's own kind and title over the announced call's", async () => {
  const { adapter, events, server } = await start(typed, { runtimeMode: 'auto-accept-edits' });
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  server.send(announce('a', 'write'));
  server.send({
    id: 93,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: { toolCallId: 'a', kind: 'execute', title: 'Run the migration' },
      options: [{ optionId: 'once', name: 'Allow once', kind: 'allow_once' }],
    },
  });
  await flush();
  expect(events.find((e) => e.type === 'request.opened')).toMatchObject({
    requestType: 'command_execution_approval',
    title: 'Run the migration',
  });
});

it('tells the launch hook the runtime mode, and nothing during a sign-in check', async () => {
  const seen: Array<string | undefined> = [];
  const hooks: AcpProviderHooks = {
    ...dummy,
    launch: ({ binaryPath, env, runtimeMode }) => {
      seen.push(runtimeMode);
      return { command: binaryPath, args: [], env };
    },
  };
  await start(hooks, { runtimeMode: 'auto' });
  const { checkAcpSignIn } = await import('./acp-adapter');
  await checkAcpSignIn(hooks, { binaryPath: 'dummy-acp', cwd: '/work', env: {} });
  expect(seen).toEqual(['auto', undefined]);
});

it('reads a permission request that names only its call from the call announced before it', async () => {
  const { adapter, events, server } = await start(dummy, { runtimeMode: 'auto-accept-edits' });
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  for (const [id, toolCallId, kind, title] of [
    [55, 'patch', 'edit', 'Edit a.ts'],
    [56, 'shell', 'execute', 'echo hi'],
  ] as const) {
    server.notify('session/update', {
      sessionId: 'native',
      update: { sessionUpdate: 'tool_call', toolCallId, kind, title, status: 'pending' },
    });
    server.send({
      id,
      method: 'session/request_permission',
      params: {
        sessionId: 'native',
        toolCall: { toolCallId },
        options: [{ optionId: 'once', name: 'Allow', kind: 'allow_once' }],
      },
    });
  }
  await flush();
  expect(server.received.find((m) => m.id === 55)?.result).toEqual({
    outcome: { outcome: 'selected', optionId: 'once' },
  });
  expect(events.filter((e) => e.type === 'request.opened')).toMatchObject([
    { requestType: 'command_execution_approval', title: 'echo hi' },
  ]);
});

it('lets vendor extensions ask questions and add items, and cancels them outside a turn', async () => {
  const hooks: AcpProviderHooks = {
    ...dummy,
    extensions: (context, on) => {
      on.request('_dummy/ask', () =>
        context.askQuestions(
          [
            {
              id: 'pick',
              question: 'Pick',
              options: [
                { label: 'A', value: 'a' },
                { label: 'B', value: 'b' },
              ],
              multiSelect: true,
              allowCustomAnswer: false,
            },
          ],
          (selected) => ({ picked: selected[0]!.values })
        )
      );
      on.notification('_dummy/note', () =>
        context.completeItem({ id: 'note', type: 'tool_call', status: 'completed', title: 'Note' })
      );
    },
  };
  const { adapter, events, server } = await start(hooks);
  server.send({ id: 40, method: '_dummy/ask', params: {} });
  await flush();
  expect(server.received.find((m) => m.id === 40)?.result).toEqual({
    outcome: { outcome: 'cancelled' },
  });
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  server.notify('_dummy/note', {});
  server.send({ id: 41, method: '_dummy/ask', params: {} });
  await flush();
  const asked = events.find((e) => e.type === 'user-input.requested');
  if (asked?.type !== 'user-input.requested') throw new Error('No question');
  await expect(adapter.respondToUserInput('s', asked.requestId, { pick: ['z'] })).rejects.toThrow(
    'offered'
  );
  await adapter.respondToUserInput('s', asked.requestId, { pick: ['a', 'b'] });
  await flush();
  expect(server.received.find((m) => m.id === 41)?.result).toEqual({ picked: ['a', 'b'] });
  expect(events.find((e) => e.type === 'item.completed')).toMatchObject({
    turnId: 't',
    item: { id: 'note', title: 'Note' },
  });
});

it('fills a stdio MCP server environment from the session for its envVars', async () => {
  const { server } = await start(dummy, {
    env: { TOKEN: 'secret', OTHER: 'unused' },
    mcpServers: {
      tools: {
        transport: 'stdio',
        command: 'node',
        args: [],
        env: { MODE: 'x' },
        envVars: ['TOKEN', 'MISSING'],
      },
    },
  });
  expect(server.received.find((m) => m.method === 'session/new')?.params?.mcpServers).toEqual([
    {
      name: 'tools',
      command: 'node',
      args: [],
      env: [
        { name: 'TOKEN', value: 'secret' },
        { name: 'MODE', value: 'x' },
      ],
    },
  ]);
});

it.each([
  ['approval-required', 'switch', false],
  ['approval-required', 'other', false],
  ['approval-required', 'atlassian', true],
  ['approval-required', 'gws', true],
  ['auto-accept-edits', 'switch', false],
  ['auto-accept-edits', 'other', false],
  ['auto-accept-edits', 'atlassian', true],
  ['auto-accept-edits', 'gws', true],
  ['auto', 'switch', false],
  ['auto', 'other', false],
  ['auto', 'atlassian', true],
  ['auto', 'gws', true],
  ['full-access', 'switch', false],
  ['full-access', 'atlassian', false],
  ['full-access', 'gws', false],
] as const)(
  "in %s a tool on %s asks: %s (Switch's own never does)",
  async (runtimeMode, toolServer, asks) => {
    const stdio = { transport: 'stdio' as const, command: 'node', args: ['server.js'] };
    const hooks: AcpProviderHooks = {
      ...dummy,
      mcpServerOf: (toolCall) => toolCall._meta?.server as string | undefined,
    };
    const { adapter, events, server } = await start(hooks, {
      runtimeMode,
      mcpServers: { switch: stdio, atlassian: stdio, gws: stdio, other: stdio },
      connectorMcpServers: ['atlassian', 'gws'],
    });
    await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
    server.send({
      id: 80,
      method: 'session/request_permission',
      params: {
        sessionId: 'native',
        toolCall: { toolCallId: 'call-80', title: 'search', _meta: { server: toolServer } },
        options: [{ optionId: 'once', name: 'Allow', kind: 'allow_once' }],
      },
    });
    await flush();
    const opened = events.filter((e) => e.type === 'request.opened');
    if (!asks) {
      expect(opened).toEqual([]);
      expect(server.received.find((m) => m.id === 80)?.result).toEqual({
        outcome: { outcome: 'selected', optionId: 'once' },
      });
      return;
    }
    expect(opened).toHaveLength(1);
    expect(opened[0]).toMatchObject({ requestType: 'mcp_tool_approval', connector: toolServer });
    expect(server.received.some((m) => m.id === 80 && m.result)).toBe(false);
  }
);

/** A provider whose CLI steers a running turn when sent another prompt, as agy does. */
const steering: AcpProviderHooks = {
  ...dummy,
  capabilities: { ...dummy.capabilities, steering: true },
};

/** The `session/prompt` requests the agent has been sent, awaiting answers. */
function prompts(server: FakeAppServer) {
  return server.received.filter((m) => m.method === 'session/prompt');
}
function answer(server: FakeAppServer, prompt: { id?: unknown }, stopReason: string) {
  server.send({ id: prompt.id as number, result: { stopReason } });
}
const turnEvents = (events: ProviderRuntimeEvent[]) =>
  events.flatMap((e) =>
    e.type === 'turn.started' || e.type === 'turn.completed'
      ? [
          e.type === 'turn.completed'
            ? `${e.type}:${e.turnId}:${e.outcome}`
            : `${e.type}:${e.turnId}`,
        ]
      : []
  );

it('steers a running turn with another prompt, ending it only with the latest prompt’s answer', async () => {
  const { adapter, events, server } = await start(steering);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'list sixty animals' });
  await server.waitFor('session/prompt');
  await expect(
    adapter.sendTurn({ sessionId: 's', turnId: 'u', expectedTurnId: 't', text: 'stop now' })
  ).resolves.toEqual({ turnId: 'u', steeredInto: 't' });
  await flush();
  const [first, second] = prompts(server);
  expect(second?.params).toEqual({
    sessionId: 'native',
    prompt: [{ type: 'text', text: 'stop now' }],
  });
  // agy answers the first prompt as soon as the second arrives, and goes on.
  answer(server, first!, 'end_turn');
  await flush();
  expect(turnEvents(events)).toEqual(['turn.started:t']);
  answer(server, second!, 'end_turn');
  await flush();
  expect(turnEvents(events)).toEqual(['turn.started:t', 'turn.completed:t:completed']);
});

it('interrupts a steered turn through its latest prompt', async () => {
  const { adapter, events, server } = await start(steering);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  await server.waitFor('session/prompt');
  await adapter.sendTurn({ sessionId: 's', turnId: 'u', expectedTurnId: 't', text: 'more' });
  await flush();
  const [first, second] = prompts(server);
  answer(server, first!, 'end_turn');
  await adapter.interruptTurn('s');
  answer(server, second!, 'cancelled');
  await flush();
  expect(server.received.some((m) => m.method === 'session/cancel')).toBe(true);
  expect(turnEvents(events)).toEqual(['turn.started:t', 'turn.completed:t:interrupted']);
});

const reject = (server: FakeAppServer, prompt: { id?: unknown }) =>
  server.send({ id: prompt.id as number, error: { code: -32603, message: 'busy' } });
const warnings = (events: ProviderRuntimeEvent[]) =>
  events.flatMap((e) => (e.type === 'runtime.warning' ? [e.message] : []));
const promptText = (prompt: { params?: Record<string, unknown> }) =>
  ((prompt.params?.prompt ?? []) as Array<{ text?: string }>).map((part) => part.text).join(' | ');

it('sends a rejected steer again in the same turn once the earlier prompt is answered', async () => {
  // agy's own order: the earlier prompt is answered as the later one arrives.
  const { adapter, events, server } = await start(steering);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  await server.waitFor('session/prompt');
  await adapter.sendTurn({ sessionId: 's', turnId: 'u', expectedTurnId: 't', text: 'more' });
  await flush();
  const [first, second] = prompts(server);
  answer(server, first!, 'end_turn');
  await flush();
  reject(server, second!);
  await flush();
  expect(warnings(events)).toEqual([
    "Dummy ACP did not take the message sent mid-turn (busy); it will be sent again when the turn's current work is done.",
  ]);
  const resent = prompts(server)[2]!;
  expect(promptText(resent)).toBe('more');
  expect(turnEvents(events)).toEqual(['turn.started:t']);
  answer(server, resent, 'end_turn');
  await flush();
  expect(turnEvents(events)).toEqual(['turn.started:t', 'turn.completed:t:completed']);
});

it('waits for the running prompt when steers are rejected, then sends them again together', async () => {
  const { adapter, events, server } = await start(steering);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  await server.waitFor('session/prompt');
  await adapter.sendTurn({ sessionId: 's', turnId: 'u', text: 'two' });
  await adapter.sendTurn({ sessionId: 's', turnId: 'v', text: 'three' });
  await flush();
  const [running, second, third] = prompts(server);
  reject(server, second!);
  await flush();
  reject(server, third!);
  await flush();
  // Two rejections in a row leave the turn running on its first prompt.
  expect(turnEvents(events)).toEqual(['turn.started:t']);
  expect(prompts(server)).toHaveLength(3);
  answer(server, running!, 'end_turn');
  await flush();
  const resent = prompts(server)[3]!;
  expect(promptText(resent)).toBe('two | three');
  expect(turnEvents(events)).toEqual(['turn.started:t']);
  answer(server, resent, 'end_turn');
  await flush();
  expect(turnEvents(events)).toEqual(['turn.started:t', 'turn.completed:t:completed']);
});

it('fails the turn, naming the message, when a resent steer is rejected again', async () => {
  const { adapter, events, server } = await start(steering);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  await server.waitFor('session/prompt');
  await adapter.sendTurn({ sessionId: 's', turnId: 'u', text: 'more' });
  await flush();
  const [first, second] = prompts(server);
  reject(server, second!);
  await flush();
  answer(server, first!, 'end_turn');
  await flush();
  reject(server, prompts(server)[2]!);
  await flush();
  expect(events.find((e) => e.type === 'turn.completed')).toMatchObject({
    turnId: 't',
    outcome: 'error',
    message: 'Dummy ACP did not take a message sent mid-turn, sent again after the turn: busy',
  });
});

it('adds up the usage of every answer in a steered turn', async () => {
  const { adapter, events, server } = await start(steering);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  await server.waitFor('session/prompt');
  await adapter.sendTurn({ sessionId: 's', turnId: 'u', text: 'more' });
  await flush();
  const [first, second] = prompts(server);
  const usage = { inputTokens: 10, outputTokens: 2, cachedReadTokens: 1, cachedWriteTokens: 0 };
  server.send({ id: first!.id as number, result: { stopReason: 'end_turn', usage } });
  server.send({ id: second!.id as number, result: { stopReason: 'end_turn', usage } });
  await flush();
  expect(events.find((e) => e.type === 'turn.completed')).toMatchObject({
    usage: [{ inputTokens: 20, outputTokens: 4, cacheReadTokens: 2, cacheWriteTokens: 0 }],
  });
});

it('refuses a steer it cannot take, sending nothing, so the host can queue it', async () => {
  const plain = await start();
  await plain.adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  await plain.server.waitFor('session/prompt');
  await expect(
    plain.adapter.sendTurn({ sessionId: 's', turnId: 'u', expectedTurnId: 't', text: 'more' })
  ).rejects.toBeInstanceOf(SteerNotSentError);

  const { adapter, server } = await start(steering);
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  await server.waitFor('session/prompt');
  await expect(
    adapter.sendTurn({ sessionId: 's', turnId: 'u', expectedTurnId: 'other', text: 'more' })
  ).rejects.toBeInstanceOf(SteerNotSentError);
  // A turn waiting on an approval would read the prompt as its answer.
  server.send({
    id: 90,
    method: 'session/request_permission',
    params: {
      sessionId: 'native',
      toolCall: { toolCallId: 'call', title: 'Run', kind: 'execute' },
      options: [{ optionId: 'once', name: 'Allow once', kind: 'allow_once' }],
    },
  });
  await flush();
  await expect(
    adapter.sendTurn({ sessionId: 's', turnId: 'u', expectedTurnId: 't', text: 'more' })
  ).rejects.toBeInstanceOf(SteerNotSentError);
  answer(server, prompts(server)[0]!, 'end_turn');
  await flush();
  await expect(
    adapter.sendTurn({ sessionId: 's', turnId: 'u', expectedTurnId: 't', text: 'more' })
  ).rejects.toBeInstanceOf(SteerNotSentError);
  expect(prompts(plain.server)).toHaveLength(1);
  expect(prompts(server)).toHaveLength(1);
});

it('queues a message sent mid-turn without an expected turn when the session cannot steer it', async () => {
  const { adapter, events, server } = await start();
  await adapter.sendTurn({ sessionId: 's', turnId: 't', text: 'go' });
  await server.waitFor('session/prompt');
  await expect(adapter.sendTurn({ sessionId: 's', turnId: 'u', text: 'next' })).resolves.toEqual({
    turnId: 'u',
  });
  await flush();
  expect(prompts(server)).toHaveLength(1);
  answer(server, prompts(server)[0]!, 'end_turn');
  await flush();
  expect(prompts(server)).toHaveLength(2);
  expect(turnEvents(events)).toEqual([
    'turn.started:t',
    'turn.completed:t:completed',
    'turn.started:u',
  ]);
});

it('advertises steering only for an executable that steers', () => {
  expect(createAcpAdapter(antigravityAcp, {}).capabilities.steering).toBe(true);
  expect(
    createAcpAdapter(antigravityAcp, { binaryPath: '/home/me/.local/bin/antigravity-acp' })
      .capabilities.steering
  ).toBe(false);
  expect(createAcpAdapter(dummy, {}).capabilities.steering).toBe(false);
});

it('steers Antigravity through agy, and not through the retired antigravity-acp', () => {
  expect(antigravityAcp.capabilities.steering).toBe(true);
  expect(antigravityAcp.steersRunningTurn?.('/usr/local/bin/agy')).toBe(true);
  expect(antigravityAcp.steersRunningTurn?.('/home/me/.local/bin/antigravity-acp')).toBe(false);
  expect(antigravityAcp.steersRunningTurn?.('/opt/agy_acp_server.par')).toBe(false);
});

it('steers a message into the running turn through the hooks steer request', async () => {
  const hooks: AcpProviderHooks = { ...dummy, steerMethod: '_vendor/steer' };
  const { adapter, server } = await start(hooks);
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  await server.waitFor('session/prompt');
  server.reply('_vendor/steer', { outcome: 'injected' });
  expect(
    await adapter.sendTurn({ sessionId: 's', turnId: 't2', text: 'also', expectedTurnId: 't1' })
  ).toEqual({ turnId: 't2', steeredInto: 't1' });
  expect(server.received.find((m) => m.method === '_vendor/steer')?.params).toEqual({
    sessionId: 'native',
    prompt: [{ type: 'text', text: 'also' }],
  });
  expect(server.received.filter((m) => m.method === 'session/prompt')).toHaveLength(1);
});

it('queues a message the agent will not steer, unless the caller required the steer', async () => {
  const hooks: AcpProviderHooks = { ...dummy, steerMethod: '_vendor/steer' };
  const { adapter, server } = await start(hooks);
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  await server.waitFor('session/prompt');
  server.replyAlways('_vendor/steer', () => ({ outcome: 'promptRequired' }));
  await expect(
    adapter.sendTurn({ sessionId: 's', turnId: 't2', text: 'now', expectedTurnId: 't1' })
  ).rejects.toBeInstanceOf(SteerNotSentError);
  expect(await adapter.sendTurn({ sessionId: 's', turnId: 't3', text: 'later' })).toEqual({
    turnId: 't3',
  });
  await expect(
    adapter.sendTurn({ sessionId: 's', turnId: 't4', text: 'x', expectedTurnId: 'gone' })
  ).rejects.toBeInstanceOf(SteerNotSentError);
});

/** A running turn `t1` whose model request has not been answered, so its prompt is not sent yet. */
async function holdingModel(hooks: AcpProviderHooks) {
  const started = await start(hooks, { systemContext: 'ctx' });
  started.server.removeAllListeners('message');
  await started.adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go', model: { id: 'm' } });
  const setModel = await started.server.waitFor('session/set_model');
  const release = async () => {
    started.server.send({ id: setModel.id, result: {} });
    return (await started.server.waitFor('session/prompt')).params?.['prompt'];
  };
  return { ...started, release };
}

it('keeps the pending context for the turn when the agent will not steer', async () => {
  const { adapter, server, release } = await holdingModel({
    ...dummy,
    steerMethod: '_vendor/steer',
  });
  server.reply('_vendor/steer', { outcome: 'promptRequired' });
  expect(await adapter.sendTurn({ sessionId: 's', turnId: 't2', text: 'now' })).toEqual({
    turnId: 't2',
  });
  expect(server.received.find((m) => m.method === '_vendor/steer')?.params?.['prompt']).toEqual([
    { type: 'text', text: 'ctx\n\nnow' },
  ]);
  expect(await release()).toEqual([{ type: 'text', text: 'ctx\n\ngo' }]);
});

it('sends the pending context once, with the message steered into the turn', async () => {
  const { adapter, server, release } = await holdingModel({
    ...dummy,
    steerMethod: '_vendor/steer',
  });
  server.reply('_vendor/steer', { outcome: 'injected' });
  expect(await adapter.sendTurn({ sessionId: 's', turnId: 't2', text: 'also' })).toEqual({
    turnId: 't2',
    steeredInto: 't1',
  });
  expect(await release()).toEqual([{ type: 'text', text: 'go' }]);
});

it('queues a message that changes the model or would pass queued ones, rather than steer it', async () => {
  agent.session = {
    models: { currentModelId: 'fast', availableModels: [{ modelId: 'fast', name: 'Fast' }] },
  };
  const hooks: AcpProviderHooks = { ...dummy, steerMethod: '_vendor/steer' };
  const { adapter, server } = await start(hooks);
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  await server.waitFor('session/prompt');
  const steered = () => server.received.filter((m) => m.method === '_vendor/steer').length;

  await expect(
    adapter.sendTurn({
      sessionId: 's',
      turnId: 't2',
      text: 'on deep',
      model: { id: 'deep' },
      expectedTurnId: 't1',
    })
  ).rejects.toThrow('It changes the model.');
  expect(
    await adapter.sendTurn({ sessionId: 's', turnId: 't3', text: 'on deep', model: { id: 'deep' } })
  ).toEqual({ turnId: 't3' });
  await expect(
    adapter.sendTurn({ sessionId: 's', turnId: 't4', text: 'next', expectedTurnId: 't1' })
  ).rejects.toBeInstanceOf(SteerNotSentError);
  expect(await adapter.sendTurn({ sessionId: 's', turnId: 't5', text: 'next' })).toEqual({
    turnId: 't5',
  });
  expect(steered()).toBe(0);
});

it('steers a message that names the model already running', async () => {
  agent.session = {
    models: { currentModelId: 'fast', availableModels: [{ modelId: 'fast', name: 'Fast' }] },
  };
  const { adapter, server } = await start({ ...dummy, steerMethod: '_vendor/steer' });
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  await server.waitFor('session/prompt');
  server.reply('_vendor/steer', { outcome: 'injected' });
  expect(
    await adapter.sendTurn({ sessionId: 's', turnId: 't2', text: 'also', model: { id: 'fast' } })
  ).toEqual({ turnId: 't2', steeredInto: 't1' });
});

const compacting: AcpProviderHooks = {
  ...dummy,
  compaction: {
    prompt: '/compact',
    progress: (update) => update._meta?.['compaction'] as AcpCompactionProgress | undefined,
  },
};
function compactionUpdate(server: FakeAppServer, progress: AcpCompactionProgress): void {
  server.notify('session/update', {
    sessionId: 'native',
    update: { sessionUpdate: 'session_info_update', _meta: { compaction: progress } },
  });
}

it('offers compaction only where the hooks say how', async () => {
  expect(await (await start()).adapter.canCompact('s')).toBe(false);
  await expect((await start()).adapter.compactSession('s')).rejects.toThrow('cannot be compacted');
  expect(await (await start(compacting)).adapter.canCompact('s')).toBe(true);
});

it('compacts with the hooks prompt between turns, holding messages until it has finished', async () => {
  const { adapter, server, events } = await start(compacting);
  const compaction = adapter.compactSession('s');
  const prompt = await server.waitFor('session/prompt');
  expect(prompt.params).toEqual({
    sessionId: 'native',
    prompt: [{ type: 'text', text: '/compact' }],
  });
  await expect(adapter.compactSession('s')).rejects.toThrow('SESSION_BUSY');
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'after' });
  await flush();
  expect(server.received.filter((m) => m.method === 'session/prompt')).toHaveLength(1);
  compactionUpdate(server, { status: 'started' });
  compactionUpdate(server, { status: 'completed' });
  server.send({ id: prompt.id, result: { stopReason: 'end_turn' } });
  await compaction;
  await flush();
  const prompts = server.received.filter((m) => m.method === 'session/prompt');
  expect(prompts.at(-1)?.params?.['prompt']).toEqual([{ type: 'text', text: 'after' }]);
  expect(events.some((e) => e.type === 'turn.started' && e.turnId === 't1')).toBe(true);
  expect(events.some((e) => 'item' in e && e.item.type === 'context_compaction')).toBe(false);
});

it('refuses to compact while a turn runs', async () => {
  const { adapter, server } = await start(compacting);
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  await server.waitFor('session/prompt');
  await expect(adapter.compactSession('s')).rejects.toThrow('SESSION_BUSY');
});

it('fails a compaction the agent reports failed, or answers without reporting', async () => {
  const { adapter, server } = await start(compacting);
  server.reply('session/prompt', () => {
    compactionUpdate(server, { status: 'started' });
    compactionUpdate(server, { status: 'failed', message: 'summary did not match' });
    return { stopReason: 'end_turn' };
  });
  await expect(adapter.compactSession('s')).rejects.toThrow(
    'Dummy ACP could not compact the session: summary did not match'
  );
  server.reply('session/prompt', { stopReason: 'end_turn' });
  await expect(adapter.compactSession('s')).rejects.toThrow(
    'Dummy ACP answered /compact (end_turn) without completing a compaction.'
  );
});

it('shows a compaction the agent runs on its own as an item of the turn', async () => {
  const { adapter, server, events } = await start(compacting);
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  const prompt = await server.waitFor('session/prompt');
  compactionUpdate(server, { status: 'started' });
  compactionUpdate(server, { status: 'completed' });
  server.send({ id: prompt.id, result: { stopReason: 'end_turn' } });
  await flush();
  expect(
    events.flatMap((e) =>
      'item' in e && e.item.type === 'context_compaction' ? [`${e.type}:${e.item.status}`] : []
    )
  ).toEqual(['item.started:in_progress', 'item.completed:completed']);
  expect(events.find((e) => e.type === 'turn.completed')).toMatchObject({ outcome: 'completed' });
});

it('shows the agents reasoning as one item per message, closed when it moves on', async () => {
  const { adapter, server, events } = await start();
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  const prompt = await server.waitFor('session/prompt');
  const update = (update: Record<string, unknown>) =>
    server.notify('session/update', { sessionId: 'native', update });
  update({
    sessionUpdate: 'agent_thought_chunk',
    messageId: 'a',
    content: { type: 'text', text: 'one ' },
  });
  update({
    sessionUpdate: 'agent_thought_chunk',
    messageId: 'a',
    content: { type: 'text', text: 'two' },
  });
  update({
    sessionUpdate: 'agent_thought_chunk',
    messageId: 'b',
    content: { type: 'text', text: 'three' },
  });
  update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: 'answer' } });
  server.send({ id: prompt.id, result: { stopReason: 'end_turn' } });
  await flush();
  const reasoning = events.flatMap((e) =>
    e.type === 'item.completed' && e.item.type === 'reasoning' ? [e.item.text] : []
  );
  expect(reasoning).toEqual(['one two', 'three']);
  expect(
    events.filter((e) => e.type === 'item.started').map((e) => 'item' in e && e.item.type)
  ).toEqual(['reasoning', 'reasoning', 'assistant_message']);
});

it('reports what a turn spent under the selected model', async () => {
  agent.session = {
    configOptions: [
      {
        id: 'model',
        type: 'select',
        currentValue: 'deep',
        options: [{ value: 'deep', name: 'Deep' }],
      },
    ],
  };
  const { adapter, server, events } = await start();
  server.reply('session/prompt', {
    stopReason: 'end_turn',
    usage: {
      inputTokens: 20,
      outputTokens: 7,
      thoughtTokens: 3,
      cachedReadTokens: 100,
      totalTokens: 130,
    },
  });
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  await flush();
  expect(events.find((e) => e.type === 'turn.completed')).toMatchObject({
    usage: [
      {
        model: 'deep',
        inputTokens: 20,
        outputTokens: 7,
        cacheReadTokens: 100,
        cacheWriteTokens: 0,
      },
    ],
  });
});

it('adds the thought tokens to the output for an agent that counts them apart', async () => {
  agent.session = {
    configOptions: [
      {
        id: 'model',
        type: 'select',
        currentValue: 'deep',
        options: [{ value: 'deep', name: 'Deep' }],
      },
    ],
  };
  const { adapter, server, events } = await start({ ...dummy, thoughtTokensSeparate: true });
  server.reply('session/prompt', {
    stopReason: 'end_turn',
    usage: {
      inputTokens: 20,
      outputTokens: 7,
      thoughtTokens: 3,
      cachedReadTokens: 100,
      totalTokens: 130,
    },
  });
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  await flush();
  expect(events.find((e) => e.type === 'turn.completed')).toMatchObject({
    usage: [
      {
        model: 'deep',
        inputTokens: 20,
        outputTokens: 10,
        cacheReadTokens: 100,
        cacheWriteTokens: 0,
      },
    ],
  });
});

it("offers the current model's reasoning effort and applies the one chosen after the model", async () => {
  agent.session = {
    configOptions: [
      {
        id: 'model',
        type: 'select',
        currentValue: 'deep',
        options: [
          { value: 'deep', name: 'Deep' },
          { value: 'fast', name: 'Fast' },
        ],
      },
      {
        id: 'effort',
        type: 'select',
        category: 'thought_level',
        currentValue: 'default',
        options: [
          { value: 'low', name: 'Low' },
          { value: 'high', name: 'High' },
        ],
      },
    ],
  };
  const { adapter, server } = await start();
  expect((await adapter.listModels('s')).map((model) => model.options)).toEqual([
    { effort: ['low', 'high'] },
    {},
  ]);
  await adapter.setModel('s', { id: 'deep', options: { effort: 'high' } });
  expect(
    server.received.filter((m) => m.method === 'session/set_config_option').map((m) => m.params)
  ).toEqual([
    { sessionId: 'native', configId: 'model', value: 'deep' },
    { sessionId: 'native', configId: 'effort', value: 'high' },
  ]);
  await expect(adapter.setModel('s', { id: 'deep', options: { effort: 'max' } })).rejects.toThrow(
    "does not offer 'max'"
  );
  await expect(adapter.setModel('s', { id: 'deep', options: { variant: 'high' } })).rejects.toThrow(
    "Dummy ACP offers no 'variant' option for deep."
  );
});

it('applies a model option saved under the key an aliases hook names', async () => {
  agent.session = {
    configOptions: [
      {
        id: 'model',
        type: 'select',
        currentValue: 'deep',
        options: [{ value: 'deep', name: 'Deep' }],
      },
      {
        id: 'effort',
        type: 'select',
        category: 'thought_level',
        currentValue: 'default',
        options: [{ value: 'high', name: 'High' }],
      },
    ],
  };
  const { adapter, server } = await start({ ...dummy, modelOptionAliases: { variant: 'effort' } });
  await adapter.setModel('s', { id: 'deep', options: { variant: 'high' } });
  expect(
    server.received.filter((m) => m.method === 'session/set_config_option').at(-1)?.params
  ).toEqual({ sessionId: 'native', configId: 'effort', value: 'high' });
});

it('fails a turn whose closing reply is the error the agent wrote in place of failing', async () => {
  const { adapter, server, events } = await start({ ...dummy, failedReply: cursorAcp.failedReply });
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  const prompt = await server.waitFor('session/prompt');
  server.notify('session/update', {
    sessionId: 'native',
    update: {
      sessionUpdate: 'agent_message_chunk',
      content: { type: 'text', text: '\n\nUpgrade your plan to continue' },
    },
  });
  server.send({ id: prompt.id, result: { stopReason: 'end_turn' } });
  await flush();
  expect(events.find((e) => e.type === 'turn.completed')).toMatchObject({
    outcome: 'error',
    message: 'Upgrade your plan to continue',
  });
});

it('says what a failed prompt said, without the error class or a bare "Internal error"', async () => {
  const { adapter, server, events } = await start();
  await adapter.sendTurn({ sessionId: 's', turnId: 't1', text: 'go' });
  const prompt = await server.waitFor('session/prompt');
  const error = {
    code: -32603,
    message: 'Internal error',
    data: { details: 'Rate limit exceeded' },
  };
  server.send({ id: prompt.id, error } as Parameters<typeof server.send>[0]);
  await flush();
  expect(events.find((e) => e.type === 'turn.completed')).toMatchObject({
    outcome: 'error',
    message: 'Rate limit exceeded',
  });
});
