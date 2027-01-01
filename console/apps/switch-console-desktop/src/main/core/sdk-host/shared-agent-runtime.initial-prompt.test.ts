import { SessionHostFailedError } from '@switch-console/agent-providers';
import { beforeEach, expect, it, vi } from 'vitest';
import type { LocationTransport } from '@main/core/locations/location-transport';
import type { Session } from '@shared/core/sessions/sessions';

const mocks = vi.hoisted(() => ({
  agent: vi.fn(),
  persistedRoom: vi.fn(),
  server: vi.fn(),
  snapshot: vi.fn(),
  commandStatus: vi.fn(),
  submit: vi.fn(),
  persist: vi.fn(),
  loadSession: vi.fn(),
  runHost: vi.fn(),
  readFailure: vi.fn(),
  exec: vi.fn(),
  specialization: vi.fn(),
  definition: vi.fn(),
  behavior: {} as Record<string, unknown>,
  ready: vi.fn(),
  sidecarEnsure: vi.fn(),
  watchers: vi.fn(),
  resolveWatcherRoot: vi.fn(),
}));

// Console runs every agent here; none was moved to a managed machine.
vi.mock('@main/core/agent-migration/managed-agents-store', () => ({
  managedRecordFor: vi.fn(async () => null),
  forgetManagedAgent: vi.fn(async () => {}),
  AgentManagedByControllerError: class AgentManagedByControllerError extends Error {},
}));
vi.mock('@main/core/managed-switch-server/session-readiness', () => ({
  ensureServerSessionReady: mocks.ready,
}));

vi.mock('./transcripts', () => ({ currentSnapshot: mocks.snapshot }));
vi.mock('./host-journal', () => ({ JournalUnavailableError: class extends Error {} }));
vi.mock('./sidecar-control', () => ({
  withSidecar: async (_agentId: string, act: (client: unknown) => Promise<unknown>) =>
    act({ ensure: mocks.sidecarEnsure }),
}));
vi.mock('./legacy-sidecar', () => ({ stopLegacySidecar: vi.fn() }));
vi.mock('@switch-console/shared/session-v1', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  snapshotSchema: { parse: (value: unknown) => value },
  commandStatusSchema: { parse: (value: unknown) => value },
}));
vi.mock('@main/core/switch-rooms/session-room-store', () => ({
  getPersistedRoomConnection: mocks.persistedRoom,
}));
vi.mock('@main/core/agents/getAgentById', () => ({ getAgentById: mocks.agent }));
vi.mock('@main/core/workspaces/workspace-session', () => ({ workspaceServer: mocks.server }));
class FakeNotRecorded extends Error {}
vi.mock('./session-commands', () => ({
  CommandNotRecordedError: FakeNotRecorded,
  sessionCommandStatus: mocks.commandStatus,
  submitSessionCommand: mocks.submit,
}));
vi.mock('@main/core/sessions/session-join', () => ({ loadSessionWithAgent: mocks.loadSession }));
vi.mock('@main/core/sessions/operations/set-initial-prompt-delivery', () => ({
  setInitialPromptDelivery: mocks.persist,
}));
vi.mock('./shared-host-deployment', () => ({
  deploySharedHost: vi.fn(async () => ({
    ctx: { exec: mocks.exec },
    root: '/tmp/host',
    entrypoint: 'run.mjs',
  })),
  runSharedHostCommand: vi.fn(),
  resolveWatcherRoot: mocks.resolveWatcherRoot,
  sharedHostBundle: async () => ({ identity: 'this-build', file: 'shared-host-this-build.mjs' }),
}));
vi.mock('./host-watchers', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  listHostWatchers: mocks.watchers,
}));
vi.mock('./local-host', () => ({
  startLocalSession: mocks.runHost,
  readLocalHostFailure: mocks.readFailure,
  localWatcherRoot: (identity: string) => `/state/sdk-watchers/${identity}`,
}));
vi.mock('./stop-shared-session', () => ({ stopSharedSession: vi.fn() }));
vi.mock('@main/core/switch-rooms/switch-notification-poller', () => ({
  switchNotificationPoller: {
    getSharedIntent: () => ({ rooms: [] }),
    clearSharedIntent: vi.fn(),
  },
}));
vi.mock('@main/core/switch-rooms/switch-room-service', () => ({
  switchRoomService: { setSessionRoom: vi.fn(), restoreConnection: vi.fn() },
}));
vi.mock('@main/core/agent-runtime/impl/provider-adapter-registry', () => ({
  providerAdapterRegistry: {
    supports: () => true,
    get: () => ({ capabilities: { approvals: true, userInput: true } }),
  },
}));
vi.mock('@main/core/agents/agent-launch-config', () => ({
  agentLaunchConfig: async (agentId: string) => ({
    specialization: await mocks.specialization(agentId),
    definition: await mocks.definition(agentId),
  }),
}));
vi.mock('@main/core/dependencies/host-dependency-store', () => ({
  hostDependencyStore: { getSelection: async () => undefined },
}));
vi.mock('@main/core/providers/plugin-registry', () => ({
  getPlugin: () => ({ behavior: mocks.behavior }),
}));
vi.mock('@main/core/feature-flags/feature-flags', () => ({
  featureFlagsService: {
    get: () => ({ flags: { local_apps: false } }),
    anyEnabled: () => false,
  },
}));
vi.mock('@main/core/local-apps/service', () => ({
  localAppsService: {
    provisionSessionMcpServers: vi.fn(async () => ({ mcpServers: {}, connectorMcpServers: [] })),
  },
}));
vi.mock('@main/lib/logger', () => ({ log: { warn: vi.fn(), error: vi.fn() } }));

const { SharedAgentRuntime, buildSharedHostConfig } = await import('./shared-agent-runtime');
const { trackCliConversationFork } = await import('@main/core/sessions/cli-conversation-forks');

const session = {
  id: 'session-1',
  agentId: 'agent-1',
  providerId: 'claude',
  agentName: 'scout',
} as Session;

function runtime() {
  return new SharedAgentRuntime({ kind: 'local' } as LocationTransport, {
    sessionId: session.id,
    sessionPath: '/work',
    sessionEnvVars: {},
  });
}

beforeEach(() => {
  mocks.persistedRoom.mockResolvedValue(null);
  vi.clearAllMocks();
  mocks.specialization.mockResolvedValue({});
  mocks.definition.mockResolvedValue(undefined);
  mocks.behavior = {};
  mocks.agent.mockResolvedValue({
    id: 'agent-1',
    name: 'scout',
    switchAgentId: 'remote-agent',
    workspaceId: 'workspace-1',
  });
  mocks.server.mockResolvedValue({ id: 'server-1' });
  mocks.ready.mockResolvedValue(undefined);
  mocks.exec.mockResolvedValue({ stdout: 'null' });
  mocks.readFailure.mockResolvedValue(null);
  // The launch reports an existing host, which is what a retry after a failed
  // first `open()` sees.
  mocks.runHost.mockResolvedValue({ stdout: JSON.stringify({ created: false }) });
  mocks.snapshot.mockResolvedValue({
    session: { epoch: 'epoch-2', connectivity: 'online', status: 'ready' },
    turns: [],
    items: [],
  });
  mocks.loadSession.mockResolvedValue({
    row: { config: { initialPrompt: 'Say hello' } },
    providerId: 'claude',
    name: 'scout',
  });
  mocks.commandStatus.mockRejectedValue(new FakeNotRecorded('No such command'));
  mocks.submit.mockResolvedValue({
    type: 'command.status',
    commandId: 'minted',
    status: 'accepted',
    code: null,
    message: null,
  });
});

it('delivers the initial prompt on a relaunch that did not create the host', async () => {
  await runtime().start(session, false, 'Say hello');

  expect(mocks.submit).toHaveBeenCalledTimes(1);
  expect(mocks.submit.mock.calls[0][1]).toMatchObject({
    sessionId: 'session-1',
    epoch: 'epoch-2',
    body: { type: 'message.send', text: 'Say hello', delivery: 'queue' },
  });
  expect(mocks.persist.mock.calls.map((call) => call[1].state)).toEqual(['pending', 'submitted']);
});

it('delivers the initial prompt of a session whose transcript holds only a continued conversation’s history', async () => {
  mocks.snapshot.mockResolvedValue({
    session: { epoch: 'epoch-2', connectivity: 'online', status: 'ready' },
    turns: [{ type: 'turn.upsert', turnId: 'imported:u1', status: 'completed', commandId: null }],
    items: [{ itemId: 'imported:u1', turnId: 'imported:u1', kind: 'user-message' }],
  });

  await runtime().start(session, false, 'Say hello');

  expect(mocks.submit).toHaveBeenCalledTimes(1);
  expect(mocks.submit.mock.calls[0][1]).toMatchObject({
    body: { type: 'message.send', text: 'Say hello' },
  });
});

it('refuses to start a continued session whose copy was never made', async () => {
  await expect(
    buildSharedHostConfig(
      { ...session, cliConversation: { nativeSessionId: 'cli-1', title: 'Fix the build' } },
      { sessionPath: '/work', sessionEnvVars: {} },
      { kind: 'local' } as LocationTransport
    )
  ).rejects.toThrow('its copy was never made');
});

it('starts a continued session with the copy its row recorded after the session was read', async () => {
  mocks.loadSession.mockResolvedValue({
    row: { config: { providerSessionId: 'copy-1' } },
    providerId: 'claude',
    name: 'scout',
  });
  await expect(
    buildSharedHostConfig(
      { ...session, cliConversation: { nativeSessionId: 'cli-1', title: 'Fix the build' } },
      { sessionPath: '/work', sessionEnvVars: {} },
      { kind: 'local' } as LocationTransport
    )
  ).resolves.toMatchObject({
    start: { input: { resume: { nativeSessionId: 'copy-1' } } },
    importHistory: true,
  });
  expect(mocks.loadSession).toHaveBeenCalledWith('session-1');
});

it('starts a session whose copy is still being made with that copy, once it is made', async () => {
  let made!: (id: string) => void;
  void trackCliConversationFork(
    'session-1',
    new Promise<string>((resolve) => {
      made = resolve;
    })
  );
  const config = buildSharedHostConfig(
    { ...session, cliConversation: { nativeSessionId: 'cli-1', title: 'Fix the build' } },
    { sessionPath: '/work', sessionEnvVars: {} },
    { kind: 'local' } as LocationTransport
  );
  made('copy-1');
  await expect(config).resolves.toMatchObject({
    start: { input: { resume: { nativeSessionId: 'copy-1' } } },
    importHistory: true,
  });
});

/** A watcher on the host, with what its process says it runs, in a record of its own or not. */
function watcherRunning(bundle: string | undefined, recordedBy = 41) {
  return new Map([
    [
      'remote-agent',
      {
        agentId: 'remote-agent',
        root: '/state/watcher',
        running: true,
        build: `/state/sdk-host/shared-host-${bundle ?? 'unknown'}.mjs`,
        enabled: true,
        spawn: true,
        stoodDown: false,
        supervisorPid: 40,
        workerPid: 41,
        workerAlive: true,
        health: {
          state: 'connected',
          detail: null,
          since: '2026-11-01T00:00:00.000Z',
          placements: {},
          pid: recordedBy,
          updatedAt: '2026-11-01T00:00:00.000Z',
          ...(bundle ? { bundle } : {}),
        },
        failure: null,
        takenOver: null,
      },
    ],
  ]);
}

const continued = {
  ...session,
  providerSessionId: 'copy-1',
  cliConversation: { nativeSessionId: 'cli-1', title: 'Fix the build' },
};

it.each([
  ['an older build', 'older-build'],
  ['a build too old to say', undefined],
])(
  'refuses a continued session before handing it to a Room watcher on %s',
  async (_label, bundle) => {
    const agent = new SharedAgentRuntime(
      { kind: 'ssh', connectionId: 'host-1', host: 'build-box' } as LocationTransport,
      { sessionId: session.id, sessionPath: '/work', sessionEnvVars: {} }
    );
    mocks.watchers.mockResolvedValue(watcherRunning(bundle));

    await expect(agent.start(continued, false, undefined, 'user')).rejects.toThrow(
      "The Room watcher on build-box does not run this version of Switch Console's host"
    );
    expect(mocks.sidecarEnsure).not.toHaveBeenCalled();
  }
);

it.each([
  ['this build', watcherRunning('this-build')],
  ['a build it cannot tell yet', watcherRunning('older-build', 40)],
  ['no watcher', new Map()],
])('hands a continued session to a host with a Room watcher on %s', async (_label, watchers) => {
  const agent = new SharedAgentRuntime(
    { kind: 'ssh', connectionId: 'host-1', host: 'build-box' } as LocationTransport,
    { sessionId: session.id, sessionPath: '/work', sessionEnvVars: {} }
  );
  mocks.watchers.mockResolvedValue(watchers);

  await agent.start(continued, false, undefined, 'user');

  expect(mocks.sidecarEnsure).toHaveBeenCalledWith(
    expect.objectContaining({ config: expect.objectContaining({ importHistory: true }) })
  );
});

it('relaunches a continued session without asking which build its Room watcher runs', async () => {
  const agent = new SharedAgentRuntime(
    { kind: 'ssh', connectionId: 'host-1', host: 'build-box' } as LocationTransport,
    { sessionId: session.id, sessionPath: '/work', sessionEnvVars: {} }
  );
  mocks.watchers.mockResolvedValue(watcherRunning('older-build'));

  await agent.start(continued, true);

  expect(mocks.watchers).not.toHaveBeenCalled();
  expect(mocks.sidecarEnsure).toHaveBeenCalledWith(
    expect.objectContaining({
      resuming: true,
      config: expect.objectContaining({ importHistory: true }),
    })
  );
});

it('hands the host how a new session started, so it can tell Switch', async () => {
  await runtime().start(session, false, 'Say hello', 'user');

  expect(mocks.runHost).toHaveBeenCalledWith(expect.any(String), expect.anything(), {
    resuming: false,
    restart: false,
    startSource: 'user',
  });
});

it('hands a remote host how a new session started, beside its config', async () => {
  const agent = new SharedAgentRuntime(
    { kind: 'ssh', connectionId: 'host-1' } as LocationTransport,
    { sessionId: session.id, sessionPath: '/work', sessionEnvVars: {} }
  );

  await agent.start(session, false, 'Say hello', 'user');

  expect(mocks.runHost).not.toHaveBeenCalled();
  expect(mocks.sidecarEnsure).toHaveBeenCalledWith(
    expect.objectContaining({ resuming: false, restart: false, startSource: 'user' })
  );
  // Beside the config, never in it: an older sidecar refuses a config key it
  // does not know, and would refuse the session with it.
  expect(mocks.sidecarEnsure.mock.calls[0][0].config).not.toHaveProperty('startSource');
});

it('hands the host no start source for a caller that gave none', async () => {
  await runtime().start(session, true);

  expect(mocks.runHost.mock.calls[0][2]).toMatchObject({ startSource: null });
});

it('accepts a host that awaits an explicit reset decision and holds the initial prompt', async () => {
  mocks.snapshot.mockResolvedValue({
    session: {
      epoch: 'epoch-2',
      connectivity: 'online',
      status: 'error',
      capabilities: { reset: true },
    },
    turns: [],
    requests: [],
    items: [],
  });

  await runtime().start(session, false, 'Say hello');

  expect(mocks.submit).not.toHaveBeenCalled();
  expect(mocks.persist).not.toHaveBeenCalled();
});

it('does not resend a prompt the server already holds', async () => {
  mocks.loadSession.mockResolvedValue({
    row: {
      config: {
        initialPrompt: 'Say hello',
        initialPromptDelivery: { commandId: 'attempt-1', state: 'pending' },
      },
    },
    providerId: 'claude',
    name: 'scout',
  });
  mocks.commandStatus.mockResolvedValue({
    type: 'command.status',
    commandId: 'attempt-1',
    status: 'applied',
    code: null,
    message: null,
  });

  await runtime().start(session, false, 'Say hello');

  expect(mocks.submit).not.toHaveBeenCalled();
  expect(mocks.persist).toHaveBeenCalledWith('session-1', {
    commandId: 'attempt-1',
    state: 'submitted',
  });
});

it('treats a lookup that fails for another reason as uncertain', async () => {
  mocks.commandStatus.mockRejectedValue(new Error('The session journal reader stopped.'));

  await runtime().start(session, false, 'Say hello');

  expect(mocks.submit).not.toHaveBeenCalled();
  expect(mocks.persist).toHaveBeenCalledTimes(1);
  expect(mocks.persist.mock.calls[0][1]).toMatchObject({
    commandId: 'initial-session-1',
    state: 'unknown',
  });
});

it.each([
  { autoApprove: false, autoMode: false, runtimeMode: 'approval-required' },
  { autoApprove: false, autoMode: true, runtimeMode: 'auto' },
  { autoApprove: true, autoMode: false, runtimeMode: 'full-access' },
  { autoApprove: true, autoMode: true, runtimeMode: 'full-access' },
])(
  'launches with the agent’s current permission settings despite a saved override ($runtimeMode)',
  async ({ autoApprove, autoMode, runtimeMode }) => {
    const savedSession = { ...session, autoApprove: !autoApprove, autoMode: !autoMode };
    mocks.agent.mockResolvedValue({
      id: 'agent-1',
      name: 'scout',
      switchAgentId: 'remote-agent',
      autoApprove,
      autoMode,
    });
    const config = await buildSharedHostConfig(
      savedSession,
      { sessionPath: '/work', sessionEnvVars: {} },
      { kind: 'local' } as LocationTransport
    );
    expect(config.start.input.runtimeMode).toBe(runtimeMode);
  }
);

it('reads updated model, effort and instructions for each launch', async () => {
  mocks.specialization
    .mockResolvedValueOnce({
      model: 'first-model',
      effort: 'low',
      instructions: 'First instructions',
    })
    .mockResolvedValueOnce({
      model: 'second-model',
      effort: 'high',
      instructions: 'Updated instructions',
    });
  const launch = () =>
    buildSharedHostConfig(session, { sessionPath: '/work', sessionEnvVars: {} }, {
      kind: 'local',
    } as LocationTransport);
  const first = await launch();
  const second = await launch();
  expect(first.start.input.model).toEqual({ id: 'first-model', options: { effort: 'low' } });
  expect(second.start.input.model).toEqual({ id: 'second-model', options: { effort: 'high' } });
  expect(second.execution?.context).toContain('Updated instructions');
  expect(second.execution?.context).not.toContain('First instructions');
});

it('starts an Antigravity session with the effort and terminal sandbox its agent sets', async () => {
  const antigravity = { ...session, providerId: 'antigravity' } as Session;
  const launch = () =>
    buildSharedHostConfig(antigravity, { sessionPath: '/work', sessionEnvVars: {} }, {
      kind: 'local',
    } as LocationTransport);
  mocks.specialization.mockResolvedValueOnce({
    effort: 'high',
    sandbox: 'true',
    instructions: 'Review pull requests.',
  });
  const set = await launch();
  expect(set.start.input.settings).toEqual({ effort: 'high', sandbox: 'true' });
  expect(set.start.input).not.toHaveProperty('model');
  const unset = await launch();
  expect(unset.start.input).not.toHaveProperty('settings');
});

it('resumes the copy a CLI conversation was continued from, starting its transcript with it', async () => {
  const config = await buildSharedHostConfig(
    {
      ...session,
      providerSessionId: 'copy-1',
      cliConversation: { nativeSessionId: 'cli-1', title: 'Fix the build' },
    },
    { sessionPath: '/work', sessionEnvVars: {} },
    { kind: 'local' } as LocationTransport
  );
  expect(config.start.input.resume).toEqual({ nativeSessionId: 'copy-1' });
  expect(config.importHistory).toBe(true);
  const ordinary = await buildSharedHostConfig(
    session,
    { sessionPath: '/work', sessionEnvVars: {} },
    { kind: 'local' } as LocationTransport
  );
  expect(ordinary.importHistory).toBeUndefined();
});

it('runs a session as the agent definition built from its config file', async () => {
  mocks.definition.mockResolvedValue({ description: 'Reviews diffs', prompt: 'Be careful.' });
  const config = await buildSharedHostConfig(
    session,
    { sessionPath: '/work', sessionEnvVars: {} },
    { kind: 'local' } as LocationTransport
  );
  expect(config.start.input.agentDefinition).toEqual({
    description: 'Reviews diffs',
    prompt: 'Be careful.',
  });
  expect(config.start.input.agentName).toBeTruthy();
  // Nothing on the host's disk is named: the definition file is not read.
  expect(config.execution?.agentDefinition).toBeUndefined();
});

it('runs a subagent watched under its parent from its own definition file', async () => {
  // The parent's config describes the parent, not the subagent.
  mocks.behavior = {
    repoAgents: { definitionPath: (name: string) => `.claude/agents/${name}.md` },
  };
  mocks.definition.mockResolvedValue({ description: 'Parent', prompt: 'Parent prompt.' });
  const config = await buildSharedHostConfig(
    { ...session, agentName: 'helper' },
    { sessionPath: '/work', sessionEnvVars: {} },
    { kind: 'local' } as LocationTransport
  );
  expect(config.start.input.agentDefinition).toBeUndefined();
  expect(config.execution?.agentDefinition).toEqual({
    name: 'helper',
    path: '.claude/agents/helper.md',
  });
});

it('names the agent and the setting when a value cannot be launched with', async () => {
  mocks.definition.mockResolvedValue({ description: 'd', prompt: 'p', effort: 'High' });
  await expect(
    buildSharedHostConfig(session, { sessionPath: '/work', sessionEnvVars: {} }, {
      kind: 'local',
    } as LocationTransport)
  ).rejects.toThrow(/Agent scout has settings its session cannot start with \(effort:/);
});

it('opens the session while auth is pending and submits the initial prompt only after readiness', async () => {
  let ready = false;
  mocks.snapshot.mockImplementation(async () => ({
    session: { epoch: 'epoch-2', connectivity: 'online', status: ready ? 'ready' : 'starting' },
    turns: [],
    items: [],
  }));
  const agent = runtime();
  await agent.start(session, false, 'Say hello');
  expect(agent.startupStatus().status).toBe('starting');
  expect(mocks.submit).not.toHaveBeenCalled();
  await agent.start(session, false, 'Say hello');
  expect(mocks.runHost).toHaveBeenCalledTimes(1);
  ready = true;
  await vi.waitFor(() => expect(agent.startupStatus().status).toBe('ready'));
  expect(mocks.submit).toHaveBeenCalledTimes(1);
});

it('keeps a background authentication failure visible without sending the first prompt', async () => {
  mocks.snapshot.mockResolvedValue({
    session: { epoch: 'epoch-2', connectivity: 'online', status: 'starting' },
    turns: [],
    items: [],
  });
  mocks.readFailure
    .mockResolvedValueOnce(null)
    .mockResolvedValue({ message: 'Sign in to the provider.' });
  const agent = runtime();
  await agent.start(session, false, 'Say hello');
  await vi.waitFor(
    () =>
      expect(agent.startupStatus()).toEqual({
        status: 'error',
        message: 'Shared SDK host failed: Sign in to the provider.',
      }),
    { timeout: 3500 }
  );
  expect(mocks.submit).not.toHaveBeenCalled();
  await expect(agent.stop()).resolves.toBeUndefined();
});

it('fails as soon as the host stops on a recorded failure, without waiting to poll for it', async () => {
  mocks.snapshot.mockRejectedValue(
    new SessionHostFailedError('Run claude auth login on this device to sign in.')
  );
  const agent = runtime();
  const started = Date.now();
  await expect(agent.start(session, false, 'Say hello')).rejects.toThrow(
    'Shared SDK host failed: Run claude auth login on this device to sign in.'
  );
  expect(Date.now() - started).toBeLessThan(1000);
  expect(agent.startupStatus()).toEqual({
    status: 'error',
    message: 'Shared SDK host failed: Run claude auth login on this device to sign in.',
  });
  expect(mocks.submit).not.toHaveBeenCalled();
});

it('still rejects deployment failures before a host connects', async () => {
  mocks.runHost.mockRejectedValueOnce(new Error('Could not deploy host.'));
  const agent = runtime();
  await expect(agent.start(session)).rejects.toThrow('Could not deploy host.');
  expect(agent.startupStatus().message).toBe('Could not deploy host.');
  expect(mocks.submit).not.toHaveBeenCalled();
});

it('reports restart progress through host replacement and authentication until ready', async () => {
  let release!: () => void;
  mocks.runHost.mockImplementationOnce(
    () =>
      new Promise<void>((resolve) => {
        release = resolve;
      })
  );
  mocks.loadSession.mockResolvedValue({ workspaceId: 'workspace-1', row: { config: {} } });
  mocks.snapshot
    .mockResolvedValueOnce({
      session: { epoch: 'old', connectivity: 'online', status: 'ready' },
      turns: [],
      items: [],
    })
    .mockResolvedValue({
      session: { epoch: 'new', connectivity: 'online', status: 'starting' },
      turns: [],
      items: [],
    });
  const agent = runtime();
  const pending = agent.restart(session);
  await vi.waitFor(() => expect(mocks.runHost).toHaveBeenCalled());
  expect(agent.startupStatus()).toEqual({
    status: 'starting',
    message: 'Stopping the previous process and starting its replacement…',
  });
  release();
  await vi.waitFor(() =>
    expect(agent.startupStatus().message).toBe(
      'Initializing the provider and checking authentication…'
    )
  );
  mocks.snapshot.mockResolvedValue({
    session: { epoch: 'new', connectivity: 'online', status: 'ready' },
    turns: [],
    items: [],
  });
  await pending;
  expect(agent.startupStatus()).toEqual({ status: 'ready', message: null });
  expect(mocks.submit).not.toHaveBeenCalled();
});

it('passes the existing conversation room as a guarded migration hint', async () => {
  mocks.persistedRoom.mockResolvedValue({ roomId: 'saved-room', switchAgentId: 'switch-agent' });
  mocks.agent.mockResolvedValue({
    id: 'agent-1',
    switchAgentId: 'switch-agent',
    providerId: 'claude',
  });
  const config = await buildSharedHostConfig(
    session,
    { sessionPath: '/work', sessionEnvVars: {} },
    { kind: 'local' } as LocationTransport
  );
  expect(config.roomConnection?.restoreRoomId).toBe('saved-room');
  mocks.persistedRoom.mockResolvedValue({ roomId: 'saved-room', switchAgentId: 'other-agent' });
  const other = await buildSharedHostConfig(session, { sessionPath: '/work', sessionEnvVars: {} }, {
    kind: 'local',
  } as LocationTransport);
  expect(other.roomConnection?.restoreRoomId).toBeUndefined();
});

it('never starts a host or replays the initial prompt while the server is not ready', async () => {
  mocks.ready.mockRejectedValueOnce(new Error('Updating Local from switch-core 0.1.0 failed'));
  const agent = runtime();

  await expect(agent.start(session, false, 'Do work')).rejects.toThrow('failed');
  expect(mocks.ready).toHaveBeenCalledWith({ id: 'server-1' });
  expect(mocks.runHost).not.toHaveBeenCalled();
  expect(mocks.submit).not.toHaveBeenCalled();
  expect(agent.startupStatus()).toMatchObject({ status: 'error' });
});

it('waits for the server’s update before starting the session', async () => {
  let ready: () => void = () => {};
  mocks.ready.mockReturnValueOnce(
    new Promise<void>((resolve) => {
      ready = resolve;
    })
  );
  const agent = runtime();
  const started = agent.start(session, false, 'Say hello');

  await vi.waitFor(() => expect(mocks.ready).toHaveBeenCalled());
  expect(agent.startupStatus()).toEqual({
    status: 'starting',
    message: 'Waiting for the Switch server to be ready…',
  });
  expect(mocks.runHost).not.toHaveBeenCalled();
  ready();
  await started;
  expect(mocks.submit).toHaveBeenCalledTimes(1);
});

it('gives a Qwen Code session the memory folder of its own agent, under its watcher’s state root', async () => {
  const qwen = { ...session, providerId: 'qwen' } as Session;
  const local = await buildSharedHostConfig(qwen, { sessionPath: '/work', sessionEnvVars: {} }, {
    kind: 'local',
  } as LocationTransport);
  expect(local.start.input.env.QWEN_CODE_MEMORY_BASE_DIR).toBe(
    '/state/sdk-watchers/remote-agent/provider-memory'
  );
  mocks.resolveWatcherRoot.mockResolvedValue({ ctx: {}, root: '/home/me/.state/remote-agent' });
  const ssh = await buildSharedHostConfig(qwen, { sessionPath: '/work', sessionEnvVars: {} }, {
    kind: 'ssh',
    host: 'box',
    dir: '/work',
    connectionId: 'c1',
  } as LocationTransport);
  expect(mocks.resolveWatcherRoot).toHaveBeenCalledWith(
    expect.objectContaining({ kind: 'ssh' }),
    '/work',
    'remote-agent'
  );
  expect(ssh.start.input.env.QWEN_CODE_MEMORY_BASE_DIR).toBe(
    '/home/me/.state/remote-agent/provider-memory'
  );
});

it('asks no other provider’s host for its watcher’s state root', async () => {
  const config = await buildSharedHostConfig(
    session,
    { sessionPath: '/work', sessionEnvVars: { KEEP: 'this' } },
    { kind: 'ssh', host: 'box', dir: '/work', connectionId: 'c1' } as LocationTransport
  );
  expect(mocks.resolveWatcherRoot).not.toHaveBeenCalled();
  expect(config.start.input.env).toEqual({ KEEP: 'this' });
});
