import { openFixture } from '@tooling/utils/db';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AppDb } from '@main/db/client';
import { agents, locations, switchServers, workspaces } from '@main/db/schema';

type Listed = { id: string; ownerId: string | null };

const mocks = vi.hoisted(() => ({
  db: undefined as AppDb | undefined,
  manageAgentSidecar: vi.fn(async (_agentId: string, _action: string) => {}),
  stopMachine: vi.fn(async (_serverId: string) => false),
  machineOwner: vi.fn(
    async (_serverId: string): Promise<'none' | 'yes' | 'no' | 'unknown'> => 'none'
  ),
  fetchMe: vi.fn(async (_server: unknown) => ({ id: 'user-b' })),
  fetchTenants: vi.fn(async (_server: unknown) => [{ id: 't-shared' }]),
  /** The agents the server lists in each workspace, by workspace id. */
  listed: new Map<string, Listed[]>(),
  askedWorkspaces: [] as string[],
}));

vi.mock('@main/db/client', () => ({
  get db() {
    if (!mocks.db) throw new Error('Test database not initialized');
    return mocks.db;
  },
}));

// Stopping an agent reaches its SDK host and records the stop; this suite is
// about which agents are stopped, and that nothing is deleted.
vi.mock('@main/core/sdk-host/sidecar-management', () => ({
  manageAgentSidecar: mocks.manageAgentSidecar,
}));
vi.mock('@main/core/embedded-controller/embedded-controllers', () => ({
  embeddedControllerService: {
    stopForDeletedAccount: mocks.stopMachine,
    enrolledBySignedInAccount: mocks.machineOwner,
  },
}));
// Asking the server who owns which agent: the gateway, each workspace in its own session.
vi.mock('./gateway-client', () => ({
  fetchMe: mocks.fetchMe,
  fetchTenants: mocks.fetchTenants,
  fetchAgents: vi.fn(),
}));
vi.mock('@main/core/workspaces/workspace-session', () => ({
  withWorkspaceSession: vi.fn(async (workspaceId: string) => {
    mocks.askedWorkspaces.push(workspaceId);
    const listed = mocks.listed.get(workspaceId);
    if (!listed) throw new Error(`Could not reach the server for ${workspaceId}`);
    return listed;
  }),
}));
// The real module opens the encrypted secrets store at import, against the database.
vi.mock('@main/core/agent-migration/managed-agents-store', () => ({
  AgentManagedByControllerError: class AgentManagedByControllerError extends Error {},
}));

const { AgentManagedByControllerError } =
  await import('@main/core/agent-migration/managed-agents-store');
const { ownedBySignedInAccount, stopForDeletedAccount } = await import('./deleted-account-agents');
const { log } = await import('@main/lib/logger');

const SERVER = { id: 'deleted-on', url: 'https://deleted-on.example.com' } as never;

/** What the account owns here, as asked before its deletion. */
function owning(
  agentIds: string[],
  patch: { unconfirmed?: string[]; machine?: 'none' | 'yes' | 'no' | 'unknown' } = {}
) {
  return {
    agents: new Set(agentIds),
    unconfirmed: patch.unconfirmed ?? [],
    machine: patch.machine ?? 'none',
  };
}

describe('stopping what this computer ran for a deleted account', () => {
  let fixture: Awaited<ReturnType<typeof openFixture>>;

  beforeEach(async () => {
    fixture = await openFixture('empty');
    mocks.db = fixture.db;
    mocks.manageAgentSidecar.mockReset().mockResolvedValue(undefined);
    mocks.stopMachine.mockReset().mockResolvedValue(false);
    mocks.machineOwner.mockReset().mockResolvedValue('none');
    mocks.fetchMe.mockClear();
    mocks.listed.clear();
    mocks.askedWorkspaces = [];
    await fixture.db
      .insert(locations)
      .values({ id: 'loc-1', name: 'repo', sshHost: '', dir: '/tmp/repo' });
    for (const id of ['deleted-on', 'other']) {
      await fixture.db
        .insert(switchServers)
        .values({ id, name: id, url: `https://${id}.example.com` });
      await fixture.db
        .insert(workspaces)
        .values({ id: `ws-${id}`, serverId: id, name: id, tenantId: 't-shared', role: 'member' });
    }
    // A workspace another account that used this Console belongs to, and this one does not.
    await fixture.db.insert(workspaces).values({
      id: 'ws-theirs',
      serverId: 'deleted-on',
      name: 'theirs',
      tenantId: 't-theirs',
      role: 'member',
    });
  });

  afterEach(() => {
    fixture.close();
    mocks.db = undefined;
  });

  async function seedAgent(
    id: string,
    serverId: string,
    patch: { ownerName?: string; switchAgentId?: string | null; workspaceId?: string } = {}
  ): Promise<void> {
    await fixture.db.insert(agents).values({
      id,
      locationId: 'loc-1',
      name: `${id}-name`,
      providerId: 'claude',
      workspaceId: patch.workspaceId ?? `ws-${serverId}`,
      switchAgentId: patch.switchAgentId === undefined ? `sw-${id}` : patch.switchAgentId,
      ownerName: patch.ownerName ?? null,
    });
  }

  it('stops only the deleted account’s agents on that server, and keeps every one of them', async () => {
    await seedAgent('mine', 'deleted-on');
    // Made by this Console too, while another account that shares the workspace was signed in.
    await seedAgent('colleagues', 'deleted-on');
    await seedAgent('loaded', 'deleted-on', { ownerName: 'A colleague' });
    await seedAgent('unlinked', 'deleted-on', { switchAgentId: null });
    await seedAgent('elsewhere', 'other');
    mocks.listed.set('ws-deleted-on', [
      { id: 'sw-mine', ownerId: 'user-b' },
      { id: 'sw-colleagues', ownerId: 'user-a' },
      { id: 'sw-loaded', ownerId: 'user-a' },
    ]);

    const owned = await ownedBySignedInAccount(SERVER);
    const result = await stopForDeletedAccount('deleted-on', owned);

    expect(result).toEqual({
      stopped: ['mine-name'],
      failed: [],
      unconfirmed: [],
      machine: false,
      machineLeftRunning: null,
    });
    expect(mocks.manageAgentSidecar.mock.calls).toEqual([['mine', 'stop']]);
    expect(await fixture.db.select().from(agents)).toHaveLength(5);
  });

  it('does not ask a workspace the account is not a member of, and leaves its agents running', async () => {
    await seedAgent('mine', 'deleted-on');
    await seedAgent('theirs', 'deleted-on', { workspaceId: 'ws-theirs' });
    mocks.listed.set('ws-deleted-on', [{ id: 'sw-mine', ownerId: 'user-b' }]);

    const owned = await ownedBySignedInAccount(SERVER);

    expect([...owned.agents]).toEqual(['sw-mine']);
    expect(owned.unconfirmed).toEqual([]);
    expect(mocks.askedWorkspaces).toEqual(['ws-deleted-on']);
  });

  it('asks nothing when this computer has no agents on that server', async () => {
    await seedAgent('elsewhere', 'other');

    expect((await ownedBySignedInAccount(SERVER)).agents.size).toBe(0);
    expect(mocks.fetchMe).not.toHaveBeenCalled();
  });

  it('leaves the agents of a workspace it cannot ask running, names them, and warns', async () => {
    const warn = vi.spyOn(log, 'warn').mockImplementation(() => {});
    await seedAgent('mine', 'deleted-on');
    await seedAgent('also-unknown', 'deleted-on');

    const owned = await ownedBySignedInAccount(SERVER);
    const result = await stopForDeletedAccount('deleted-on', owned);

    expect(result.stopped).toEqual([]);
    expect(result.unconfirmed.sort()).toEqual(['also-unknown-name', 'mine-name']);
    expect(mocks.manageAgentSidecar).not.toHaveBeenCalled();
    expect(warn).toHaveBeenCalledWith(
      expect.stringContaining('leaving them running'),
      expect.objectContaining({
        event: 'deleted_account_agents_unconfirmed',
        workspaceId: 'ws-deleted-on',
        error: 'Could not reach the server for ws-deleted-on',
      })
    );
    warn.mockRestore();
  });

  it('leaves every agent running, named, when the server cannot say who is signed in', async () => {
    vi.spyOn(log, 'warn').mockImplementation(() => {});
    await seedAgent('mine', 'deleted-on');
    mocks.fetchMe.mockRejectedValueOnce(new Error('fetch failed'));

    const owned = await ownedBySignedInAccount(SERVER);

    expect(owned).toEqual({ agents: new Set(), unconfirmed: ['mine-name'], machine: 'none' });
    vi.mocked(log.warn).mockRestore();
  });

  it('retires this computer’s machine only when the deleted account enrolled it', async () => {
    vi.spyOn(log, 'warn').mockImplementation(() => {});
    mocks.stopMachine.mockResolvedValue(true);

    const theirs = await stopForDeletedAccount('deleted-on', owning([], { machine: 'yes' }));
    expect(theirs).toMatchObject({ machine: true, machineLeftRunning: null });
    expect(mocks.stopMachine).toHaveBeenCalledOnce();

    mocks.stopMachine.mockClear();
    const another = await stopForDeletedAccount('deleted-on', owning([], { machine: 'no' }));
    expect(another).toMatchObject({ machine: false, machineLeftRunning: 'another_account' });
    const unknown = await stopForDeletedAccount('deleted-on', owning([], { machine: 'unknown' }));
    expect(unknown).toMatchObject({ machine: false, machineLeftRunning: 'unconfirmed' });
    const none = await stopForDeletedAccount('deleted-on', owning([], { machine: 'none' }));
    expect(none).toMatchObject({ machine: false, machineLeftRunning: null });
    expect(mocks.stopMachine).not.toHaveBeenCalled();
    vi.mocked(log.warn).mockRestore();
  });

  it('asks whose machine this computer is with the rest', async () => {
    mocks.machineOwner.mockResolvedValue('no');

    expect((await ownedBySignedInAccount(SERVER)).machine).toBe('no');
    expect(mocks.machineOwner).toHaveBeenCalledWith('deleted-on');
  });

  it('says which agents could not be stopped, and still stops the rest and the machine', async () => {
    await seedAgent('a', 'deleted-on');
    await seedAgent('b', 'deleted-on');
    mocks.manageAgentSidecar.mockImplementation(async (agentId) => {
      if (agentId === 'a') throw new Error('The host build-box is unreachable.');
    });
    mocks.stopMachine.mockResolvedValue(true);

    const result = await stopForDeletedAccount(
      'deleted-on',
      owning(['sw-a', 'sw-b'], { machine: 'yes' })
    );

    expect(result.stopped).toEqual(['b-name']);
    expect(result.failed).toEqual([
      { name: 'a-name', error: 'The host build-box is unreachable.' },
    ]);
    expect(result.machine).toBe(true);
    expect(mocks.stopMachine).toHaveBeenCalledWith('deleted-on');
  });

  it('leaves an agent that moved onto the managed machine to stop with it', async () => {
    await seedAgent('moved', 'deleted-on');
    mocks.manageAgentSidecar.mockRejectedValue(new AgentManagedByControllerError('moved-name'));
    mocks.stopMachine.mockResolvedValue(true);

    const result = await stopForDeletedAccount(
      'deleted-on',
      owning(['sw-moved'], { machine: 'yes' })
    );

    expect(result).toEqual({
      stopped: [],
      failed: [],
      unconfirmed: [],
      machine: true,
      machineLeftRunning: null,
    });
  });
});
