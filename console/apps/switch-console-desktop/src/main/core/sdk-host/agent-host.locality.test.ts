import { beforeEach, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  location: vi.fn(),
  deploy: vi.fn(),
  runCommand: vi.fn(),
  startLocal: vi.fn(),
  stopLocal: vi.fn(),
  exec: vi.fn(),
  stopped: vi.fn(),
  removeRoots: vi.fn(),
  agentById: vi.fn(),
  ssh: vi.fn(),
  ready: vi.fn(),
  server: vi.fn(),
  bringUp: vi.fn(),
  managed: vi.fn(),
}));

vi.mock('@main/core/agent-migration/managed-agents-store', () => ({
  managedRecordFor: mocks.managed,
  forgetManagedAgent: vi.fn(async () => {}),
  AgentManagedByControllerError: class AgentManagedByControllerError extends Error {},
}));
vi.mock('@main/core/managed-switch-server/session-readiness', () => ({
  ensureServerSessionReady: mocks.ready,
}));
vi.mock('@main/core/switch-servers/servers-store', () => ({ getServer: mocks.server }));

vi.mock('@main/core/switch-rooms/auto-session-store', () => ({
  listStoppedControllerAgentIds: mocks.stopped,
}));

vi.mock('@main/core/agents/getAgentById', () => ({ getAgentById: mocks.agentById }));
vi.mock('@main/core/ssh/connect/connect-agent-ssh', () => ({ ensureSshConnected: mocks.ssh }));
vi.mock('@main/core/execution-context/ssh-execution-context', () => ({
  SshExecutionContext: class {
    exec = mocks.exec;
  },
}));
vi.mock('@main/core/agents/agent-location', () => ({ getAgentLocation: mocks.location }));
vi.mock('@main/core/agents/updateAgent', () => ({ updateAgent: vi.fn() }));
vi.mock('@main/core/locations/location-manager', () => ({
  locationManager: {
    openLocation: async () => ({ success: true, data: { fs: {}, settings: {} } }),
  },
}));
vi.mock('@main/core/locations/location-runtime-factory', () => ({
  resolveSessionEnv: async () => ({ sessionEnvVars: {} }),
}));
vi.mock('./shared-agent-runtime', () => ({
  buildSharedHostConfig: async () => ({
    session: { sessionId: 'watcher', agentId: 'switch-agent-1' },
    execution: { credentialsPath: '/work/.switch/agents/scout.json' },
  }),
}));
vi.mock('./shared-host-deployment', () => ({
  deploySharedHost: mocks.deploy,
  runSharedHostCommand: mocks.runCommand,
}));
vi.mock('./watcher-inspection', () => ({
  removeWatcherRoots: 'fs.rmSync(root)',
}));
vi.mock('./watcher-bring-up', () => ({
  AUTO_APPROVE_CHOICE_FILE: 'auto-approve.json',
  bringUpRemoteWatcher: mocks.bringUp,
}));
vi.mock('./adopt-subagent', () => ({ adoptSubagent: vi.fn() }));
vi.mock('./local-host', () => ({
  startLocalWatcher: mocks.startLocal,
  stopLocalWatcher: mocks.stopLocal,
  removeLocalWatcherRoots: mocks.removeRoots,
}));

const { applyControllerState, configureAgentHost, discardControllerState } =
  await import('./agent-host');
const { controllerConnectionId } = await import('@switch-console/agent-providers');

beforeEach(() => {
  vi.clearAllMocks();
  mocks.deploy.mockResolvedValue({
    ctx: { exec: mocks.exec },
    root: '/state/watcher',
    entrypoint: 'shared-host.mjs',
  });
  mocks.exec.mockResolvedValue({ stdout: '' });
  mocks.bringUp.mockResolvedValue({ root: '/state/watcher', runtimeMode: null, legacyStopped: [] });
  mocks.stopped.mockResolvedValue([]);
  mocks.agentById.mockResolvedValue({
    id: 'agent-1',
    name: 'scout',
    switchAgentId: 'switch-agent-1',
    providerId: 'claude',
    serverId: 'server-1',
  });
  mocks.server.mockResolvedValue({ id: 'server-1', name: 'Local', managed: true });
  mocks.ready.mockResolvedValue(undefined);
  mocks.managed.mockResolvedValue(null);
});

it('leaves an agent moved to a managed machine to its controller', async () => {
  mocks.location.mockResolvedValue({ id: 'local', dir: '/work', sshHost: null });
  mocks.managed.mockResolvedValue({ agentId: 'agent-1' });
  await applyControllerState('agent-1', 'restore', 'host');
  expect(mocks.startLocal).not.toHaveBeenCalled();
  expect(mocks.stopLocal).not.toHaveBeenCalled();
  await expect(
    configureAgentHost('agent-1', { connected: true, spawning: true }, 'explicit')
  ).rejects.toThrow();
  expect(mocks.startLocal).not.toHaveBeenCalled();
  // Standing its watcher down is how it moves, so that still goes through.
  await configureAgentHost('agent-1', { connected: false, spawning: false }, 'restore');
  expect(mocks.stopLocal).toHaveBeenCalledWith('switch-agent-1', 'watcher');
});

it('watches a local agent inside Console without deploying a host', async () => {
  mocks.location.mockResolvedValue({ id: 'local', dir: '/work', sshHost: null });
  await configureAgentHost('agent-1', { connected: true, spawning: true }, 'explicit');
  expect(mocks.startLocal).toHaveBeenCalled();
  expect(mocks.deploy).not.toHaveBeenCalled();
  expect(mocks.runCommand).not.toHaveBeenCalled();
});

it('gives the watcher the agent’s controller connection, not a fresh one', async () => {
  mocks.location.mockResolvedValue({ id: 'local', dir: '/work', sshHost: null });
  await configureAgentHost('agent-1', { connected: true, spawning: true }, 'explicit');
  // Derived from the Switch agent id, so a second Console watching this agent
  // reopens this connection rather than opening one the server cannot tell is
  // the same role.
  expect(mocks.startLocal.mock.calls[0][0].roomConnection).toEqual({
    connectionId: controllerConnectionId('switch-agent-1'),
  });
});

it('stops a local agent through Console rather than a deployed host', async () => {
  mocks.location.mockResolvedValue({ id: 'local', dir: '/work', sshHost: null });
  await configureAgentHost('agent-1', { connected: false, spawning: false }, 'explicit');
  expect(mocks.stopLocal).toHaveBeenCalledWith('switch-agent-1', 'watcher');
  expect(mocks.deploy).not.toHaveBeenCalled();
});

it('brings a watcher on an SSH host up in one command there', async () => {
  mocks.location.mockResolvedValue({
    id: 'remote',
    dir: '/work',
    sshHost: 'builder',
    connectionId: 'connection-1',
  });
  await configureAgentHost('agent-1', { connected: true, spawning: true }, 'explicit');
  expect(mocks.bringUp).toHaveBeenCalledOnce();
  expect(mocks.bringUp.mock.calls[0][0]).toMatchObject({
    transport: expect.objectContaining({ kind: 'ssh' }),
    repoDir: '/work',
    identity: 'switch-agent-1',
    credentialsPath: '/work/.switch/agents/scout.json',
    state: { connected: true, spawning: true },
    config: expect.objectContaining({
      session: expect.objectContaining({ agentId: 'switch-agent-1' }),
    }),
  });
  // Not the per-agent deploy and launch it replaces.
  expect(mocks.deploy).not.toHaveBeenCalled();
  expect(mocks.runCommand).not.toHaveBeenCalled();
  expect(mocks.startLocal).not.toHaveBeenCalled();
});

it.each([
  // A restore is nobody asking for this watcher back, so a host that stood down
  // after a takeover stays down across a Console restart. An explicit start is
  // somebody asking, and clears the marker on the same hop.
  ['restore', true, 'false'],
  ['explicit', true, 'true'],
  ['restore', false, 'true'],
] as const)(
  'tells an SSH host whether a %s to connected=%s clears standing down',
  async (intent, connected, clear) => {
    mocks.location.mockResolvedValue({ id: 'remote', dir: '/work', sshHost: 'builder' });
    await configureAgentHost('agent-1', { connected, spawning: connected }, intent);
    expect(mocks.bringUp.mock.calls[0][0]).toMatchObject({
      state: { connected, spawning: connected },
      clear: clear === 'true',
    });
  }
);

it('tells an SSH host to connect without spawning when auto-start is off', async () => {
  mocks.location.mockResolvedValue({ id: 'remote', dir: '/work', sshHost: 'builder' });
  await configureAgentHost('agent-1', { connected: true, spawning: false }, 'explicit');
  expect(mocks.bringUp.mock.calls[0][0]).toMatchObject({
    state: { connected: true, spawning: false },
    clear: true,
  });
});

it('passes the spawn decision to a local watcher', async () => {
  mocks.location.mockResolvedValue({ id: 'local', dir: '/work', sshHost: null });
  await configureAgentHost('agent-1', { connected: true, spawning: false }, 'explicit');
  expect(mocks.startLocal.mock.calls[0][1]).toEqual({ intent: 'explicit', spawning: false });
});

it('connects an agent nobody stopped, and lets it start sessions', async () => {
  mocks.location.mockResolvedValue({ id: 'local', dir: '/work', sshHost: null });
  await applyControllerState('agent-1', 'restore', 'host');
  expect(mocks.startLocal.mock.calls[0][1]).toEqual({ intent: 'restore', spawning: true });
});

it('discards a local agent’s controller state inside Console', async () => {
  mocks.location.mockResolvedValue({ id: 'local', dir: '/work', sshHost: null });
  await discardControllerState('agent-1');
  expect(mocks.removeRoots).toHaveBeenCalledWith('switch-agent-1');
  expect(mocks.exec).not.toHaveBeenCalled();
});

it('discards a deployed agent’s controller state on the host that holds it', async () => {
  mocks.location.mockResolvedValue({ id: 'remote', dir: '/work', sshHost: 'builder' });
  await discardControllerState('agent-1');
  expect(mocks.removeRoots).not.toHaveBeenCalled();
  // Removed by the Switch identity the roots are keyed and journalled under,
  // not by the local agent row that is about to disappear.
  expect(mocks.exec).toHaveBeenCalledWith('node', [
    '-e',
    expect.stringContaining('rmSync'),
    'switch-agent-1',
  ]);
});

it('has no controller state to discard for an agent never linked to Switch', async () => {
  mocks.agentById.mockResolvedValue({ id: 'agent-1', name: 'scout', switchAgentId: null });
  await discardControllerState('agent-1');
  expect(mocks.removeRoots).not.toHaveBeenCalled();
  expect(mocks.exec).not.toHaveBeenCalled();
  expect(mocks.location).not.toHaveBeenCalled();
});

it('leaves a stopped controller off the air', async () => {
  mocks.location.mockResolvedValue({ id: 'local', dir: '/work', sshHost: null });
  mocks.stopped.mockResolvedValue(['agent-1']);
  await applyControllerState('agent-1', 'restore', 'host');
  expect(mocks.stopLocal).toHaveBeenCalledWith('switch-agent-1', 'watcher');
  expect(mocks.startLocal).not.toHaveBeenCalled();
});

it('connects only once the agent’s managed server is ready', async () => {
  mocks.location.mockResolvedValue({ id: 'local', dir: '/work', sshHost: null });
  let ready: () => void = () => {};
  mocks.ready.mockReturnValue(
    new Promise<void>((resolve) => {
      ready = resolve;
    })
  );
  const connecting = configureAgentHost('agent-1', { connected: true, spawning: true }, 'restore');
  await vi.waitFor(() =>
    expect(mocks.ready).toHaveBeenCalledWith(expect.objectContaining({ id: 'server-1' }))
  );
  expect(mocks.startLocal).not.toHaveBeenCalled();
  ready();
  await connecting;
  expect(mocks.startLocal).toHaveBeenCalled();
});

it('never connects to a server whose update failed', async () => {
  mocks.location.mockResolvedValue({
    id: 'remote',
    dir: '/work',
    sshHost: 'builder',
    connectionId: 'connection-1',
  });
  mocks.ready.mockRejectedValue(new Error('Updating Local from switch-core 0.1.0 failed'));
  await expect(
    configureAgentHost('agent-1', { connected: true, spawning: true }, 'restore')
  ).rejects.toThrow('failed');
  expect(mocks.bringUp).not.toHaveBeenCalled();
  expect(mocks.startLocal).not.toHaveBeenCalled();
});

it('stands a watcher down without waiting for its server', async () => {
  mocks.location.mockResolvedValue({ id: 'local', dir: '/work', sshHost: null });
  mocks.ready.mockRejectedValue(new Error('update failed'));
  await configureAgentHost('agent-1', { connected: false, spawning: false }, 'explicit');
  expect(mocks.ready).not.toHaveBeenCalled();
  expect(mocks.stopLocal).toHaveBeenCalledWith('switch-agent-1', 'watcher');
});
