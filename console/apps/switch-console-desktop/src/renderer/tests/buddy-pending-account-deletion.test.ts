// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { runInAction } from 'mobx';
import { observer } from 'mobx-react-lite';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { SwitchServer, SwitchUser } from '@shared/core/switch-servers/switch-servers';

/**
 * Deleting an account, the server removes its agents before the account
 * itself. In between, an agents list read as still signed in comes back
 * without switch-buddy, and the app offers "Meet switch-buddy" to an account
 * that is going.
 */

const rpc = vi.hoisted(() => ({
  managedAgents: { list: vi.fn() },
  switchServers: { deleteAccount: vi.fn(), getConnectionStatus: vi.fn() },
  workspaces: {
    list: vi.fn(async () => []),
    getActiveId: vi.fn(async () => null),
    serversWithoutMembership: vi.fn(async () => []),
  },
}));
vi.mock('@renderer/lib/ipc', () => ({ events: { on: () => () => {} }, rpc }));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: () => ({ switch_buddy: true, agent_management: true }),
}));
vi.mock('@renderer/features/managed-agents/use-user-changes', () => ({
  useUserChangesLive: () => false,
}));
vi.mock('@renderer/features/switch-servers/server-availability', () => ({
  serverAvailability: () => 'available',
}));
vi.mock('@renderer/features/switch-buddy/own-buddies', () => ({ recordOwnBuddy: () => {} }));
vi.mock('@renderer/features/locations/stores/agents-store', () => ({ agentsStore: {} }));
vi.mock('@renderer/features/remote-hosts/host-reachability-store', () => ({
  hostReachabilityStore: { isBlocked: () => false },
}));
vi.mock('@renderer/lib/stores/app-state', () => ({
  appState: { navigation: { revalidate: () => {} } },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: {
    activeServerId: 'srv',
    idOnServerInScope: () => 'ws',
    refresh: async () => {},
  },
}));

const { useBuddyPending } = await import('@renderer/features/switch-buddy/buddy-pending');
const { switchServersStore } =
  await import('@renderer/features/switch-servers/switch-servers-store');
const { MANAGED_AGENTS_KEY } =
  await import('@renderer/features/managed-agents/use-managed-agents-key');

const SERVER = { id: 'srv', name: 'Switch', url: 'https://switch.example.com' } as SwitchServer;
const USER = { id: 'u-1', name: 'Ada', email: 'ada@example.com' } as SwitchUser;
const BUDDY = { agentId: 'a-1', name: 'switch-buddy-ada' };

/** Every answer `useBuddyPending` gave, in order. */
let seen: boolean[] = [];
const Probe = observer(function Probe() {
  seen.push(useBuddyPending('srv'));
  return null;
});

let root: Root | null = null;
let queryClient: QueryClient;

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function settle(): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

/** What a change notice or the poll does: ask for the list again. */
async function listChanged(): Promise<void> {
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY] });
  });
  await settle();
}

beforeEach(async () => {
  vi.clearAllMocks();
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  seen = [];
  queryClient = new QueryClient();
  runInAction(() => {
    switchServersStore.servers = [SERVER];
    switchServersStore.statuses.set('srv', { serverId: 'srv', connected: true, user: USER });
  });
  rpc.managedAgents.list.mockResolvedValue([BUDDY]);
  const container = document.createElement('div');
  root = createRoot(container);
  await act(async () =>
    root!.render(createElement(QueryClientProvider, { client: queryClient }, createElement(Probe)))
  );
  await settle();
  expect(rpc.managedAgents.list).toHaveBeenCalledTimes(1);
  // The server has deleted the agents, and not the account yet.
  rpc.managedAgents.list.mockResolvedValue([]);
});

afterEach(() => {
  act(() => root?.unmount());
  root = null;
  queryClient.clear();
});

describe('switch-buddy while the account is being deleted', () => {
  it('is never offered as missing', async () => {
    const request = deferred<unknown>();
    rpc.switchServers.deleteAccount.mockReturnValue(request.promise);
    rpc.switchServers.getConnectionStatus.mockResolvedValue({
      serverId: 'srv',
      connected: false,
      user: null,
    });

    const deleting = switchServersStore.deleteAccount('srv', USER.email);
    await settle();
    await listChanged();
    expect(rpc.managedAgents.list).toHaveBeenCalledTimes(1);

    await act(async () => {
      request.resolve({
        finished: true,
        stopped: { stopped: [], failed: [], unconfirmed: [], machine: false },
      });
      await deleting;
    });
    await listChanged();

    expect(seen).not.toContain(true);
  });

  it('is read again once the server refuses the deletion', async () => {
    rpc.switchServers.deleteAccount.mockRejectedValue(new Error('Leave your organizations first.'));
    rpc.switchServers.getConnectionStatus.mockResolvedValue({
      serverId: 'srv',
      connected: true,
      user: USER,
    });
    rpc.managedAgents.list.mockResolvedValue([BUDDY]);

    await act(async () => {
      await expect(switchServersStore.deleteAccount('srv', USER.email)).rejects.toThrow(
        'Leave your organizations first.'
      );
    });
    await listChanged();

    expect(switchServersStore.isConnected('srv')).toBe(true);
    expect(rpc.managedAgents.list).toHaveBeenCalledTimes(2);
    expect(seen).not.toContain(true);
  });
});
