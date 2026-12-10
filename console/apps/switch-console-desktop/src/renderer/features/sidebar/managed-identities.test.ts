import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const servers = vi.hoisted(() => ({
  servers: [{ id: 'srv' }],
  user: 'user-1' as string | null,
}));

const local = vi.hoisted(() => ({
  agents: [] as { id: string; workspaceId: string; switchAgentId: string }[],
  moved: new Set<string>(),
  ensure: vi.fn(async (_ids: unknown) => {}),
  listeners: [] as ((event: unknown) => void)[],
  roomsPushed: false,
  failedWorkspaces: [] as { id: string; name: string }[],
  membershipFailed: false,
}));

vi.mock('@renderer/lib/ipc', () => ({
  events: {
    on: (_channel: unknown, listener: (event: unknown) => void) => {
      local.listeners.push(listener);
      return () => {};
    },
  },
  rpc: { workspaces: { backfillAgentIcons: async () => ({}) } },
}));
vi.mock('@renderer/features/locations/stores/agents-store', () => ({
  agentsStore: {
    load: async () => {},
    byLocation: { get: () => local.agents },
    isMoved: (id: string) => local.moved.has(id),
  },
}));
vi.mock('@renderer/lib/stores/app-state', () => ({
  sidebarStore: { orderedLocations: [{ id: 'loc' }] },
}));
vi.mock('@renderer/features/switch-servers/switch-rooms-store', () => ({
  switchRoomsStore: {
    ensureMembershipsFor: local.ensure,
    loadRoomNames: async () => {},
    workspaceIdsInScope: ['ws-a'],
    get workspacesThatFailedToLoad() {
      return local.failedWorkspaces;
    },
    get membershipFailedInScope() {
      return local.membershipFailed;
    },
  },
}));
vi.mock('@renderer/features/managed-agents/use-user-changes', () => ({
  pushesChanges: (serverId: string, workspaceId: string, kind: string) =>
    local.roomsPushed && serverId === 'srv' && workspaceId === 'ws-a' && kind === 'room',
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    get servers() {
      return servers.servers;
    },
    statusFor: () => (servers.user ? { user: { id: servers.user } } : null),
    isConnected: () => true,
  },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { idOnServerInScope: () => 'ws-a', serverIdFor: () => 'srv' },
}));

const {
  managedIdentities,
  refreshSidebarOnRoomChanges,
  refreshSidebarRoomState,
  ROOM_STATE_RECONCILE_MS,
  roomStateReconcileDue,
  switchIdentities,
} = await import('./sidebar-tree-data');
const { queryClient } = await import('@renderer/lib/query-client');

describe('managedIdentities', () => {
  beforeEach(() => {
    queryClient.clear();
    servers.user = 'user-1';
  });

  it('reads the current user’s agent list only, not machines kept under the same prefix', () => {
    queryClient.setQueryData(
      ['managed-agents', 'srv', 'ws-a', 'user-1'],
      [{ agentId: 'buddy', workspaceId: 'ws-a' }, { agentId: 'buddy', workspaceId: 'ws-a' }, {}]
    );
    queryClient.setQueryData(['managed-agents', 'srv', 'machines', 'ws-a'], [{ machine_id: 'm1' }]);
    expect(managedIdentities()).toEqual([{ workspaceId: 'ws-a', switchAgentId: 'buddy' }]);
  });

  it('leaves another account’s list alone after switching accounts', () => {
    queryClient.setQueryData(
      ['managed-agents', 'srv', 'ws-a', 'user-1'],
      [{ agentId: 'old-users-agent', workspaceId: 'ws-a' }]
    );
    servers.user = 'user-2';
    expect(managedIdentities()).toEqual([]);
    queryClient.setQueryData(
      ['managed-agents', 'srv', 'ws-a', 'user-2'],
      [{ agentId: 'mine', workspaceId: 'ws-a' }]
    );
    expect(managedIdentities()).toEqual([{ workspaceId: 'ws-a', switchAgentId: 'mine' }]);
  });
});

describe('local membership tracking', () => {
  beforeEach(() => {
    queryClient.clear();
    servers.user = 'user-1';
    local.agents = [{ id: 'moved-row', workspaceId: 'ws-a', switchAgentId: 'gone' }];
    local.moved = new Set(['moved-row']);
    local.ensure.mockClear();
  });

  it('does not track a moved local row, so an empty managed list leaves its rooms unlisted', async () => {
    queryClient.setQueryData(['managed-agents', 'srv', 'ws-a', 'user-1'], []);
    expect(switchIdentities()).toEqual([]);
    await refreshSidebarRoomState(true);
    expect(local.ensure).toHaveBeenCalledWith([], { force: true });
  });

  it('refreshes when a server says a room changed, and not for other kinds', async () => {
    vi.useFakeTimers();
    try {
      local.listeners = [];
      refreshSidebarOnRoomChanges();
      const [listener] = local.listeners;
      listener({
        type: 'changed',
        serverId: 'srv',
        workspaceId: null,
        changes: [{ kind: 'machine', id: 'm' }],
      });
      await vi.runAllTimersAsync();
      expect(local.ensure).not.toHaveBeenCalled();
      listener({
        type: 'changed',
        serverId: 'srv',
        workspaceId: null,
        changes: [{ kind: 'room', id: 'r' }],
      });
      await vi.runAllTimersAsync();
      expect(local.ensure).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('refreshing on room notices', () => {
  const roomNotice = (id: string) => ({
    type: 'changed',
    serverId: 'srv',
    workspaceId: 'ws-a',
    changes: [{ kind: 'room', id }],
  });

  beforeEach(() => {
    vi.useFakeTimers();
    local.listeners = [];
    local.agents = [];
    local.ensure.mockClear();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('reads once for a burst of notices, after a delay that differs per Console', async () => {
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    const stop = refreshSidebarOnRoomChanges();
    const [listener] = local.listeners;
    for (let i = 0; i < 50; i++) listener(roomNotice(`r${i}`));
    await vi.advanceTimersByTimeAsync(2_999);
    expect(local.ensure).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(local.ensure).toHaveBeenCalledTimes(1);

    // A notice after that read starts a read of its own.
    listener(roomNotice('later'));
    await vi.runAllTimersAsync();
    expect(local.ensure).toHaveBeenCalledTimes(2);
    stop();
  });

  it('reads once when a socket that sends room notices opens, and not for one that does not', async () => {
    const stop = refreshSidebarOnRoomChanges();
    const [listener] = local.listeners;
    listener({ type: 'live', serverId: 'srv', workspaceId: 'ws-a', kinds: ['machine'] });
    await vi.runAllTimersAsync();
    expect(local.ensure).not.toHaveBeenCalled();
    listener({ type: 'live', serverId: 'srv', workspaceId: 'ws-a', kinds: ['machine', 'room'] });
    await vi.runAllTimersAsync();
    expect(local.ensure).toHaveBeenCalledTimes(1);
    stop();
  });

  it('drops a pending read when it stops', async () => {
    const stop = refreshSidebarOnRoomChanges();
    local.listeners[0](roomNotice('r'));
    stop();
    await vi.runAllTimersAsync();
    expect(local.ensure).not.toHaveBeenCalled();
  });
});

describe('roomStateReconcileDue', () => {
  beforeEach(() => {
    local.agents = [];
    local.roomsPushed = false;
    local.failedWorkspaces = [];
    local.membershipFailed = false;
  });

  it('reads on every tick while rooms are not pushed', async () => {
    await refreshSidebarRoomState(true);
    expect(roomStateReconcileDue(Date.now())).toBe(true);
  });

  it('reads only every few minutes while rooms are pushed', async () => {
    local.roomsPushed = true;
    await refreshSidebarRoomState(true);
    const readAt = Date.now();
    expect(roomStateReconcileDue(readAt + ROOM_STATE_RECONCILE_MS)).toBe(false);
    expect(roomStateReconcileDue(readAt + 4 * 60_000)).toBe(false);
    expect(roomStateReconcileDue(readAt + 5 * 60_000)).toBe(true);
  });

  it('keeps the short rate while rooms are pushed if the last read failed', async () => {
    local.roomsPushed = true;
    local.failedWorkspaces = [{ id: 'ws-a', name: 'A' }];
    await refreshSidebarRoomState(true);
    expect(roomStateReconcileDue(Date.now())).toBe(true);
  });

  it('keeps the short rate while rooms are pushed if an agent’s rooms failed to load here', async () => {
    local.roomsPushed = true;
    local.membershipFailed = true;
    await refreshSidebarRoomState(true);
    expect(roomStateReconcileDue(Date.now())).toBe(true);
  });
});
