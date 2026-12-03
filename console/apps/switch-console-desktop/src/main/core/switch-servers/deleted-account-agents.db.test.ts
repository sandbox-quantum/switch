import { openFixture } from '@tooling/utils/db';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AppDb } from '@main/db/client';
import { agents, locations, switchServers, workspaces } from '@main/db/schema';

const mocks = vi.hoisted(() => ({
  db: undefined as AppDb | undefined,
  manageAgentSidecar: vi.fn(async (_agentId: string, _action: string) => {}),
  stopMachine: vi.fn(async (_serverId: string) => false),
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
  embeddedControllerService: { stopForDeletedAccount: mocks.stopMachine },
}));
// The real module opens the encrypted secrets store at import, against the database.
vi.mock('@main/core/agent-migration/managed-agents-store', () => ({
  AgentManagedByControllerError: class AgentManagedByControllerError extends Error {},
}));

const { AgentManagedByControllerError } =
  await import('@main/core/agent-migration/managed-agents-store');
const { stopForDeletedAccount } = await import('./deleted-account-agents');

describe('stopping what this computer ran for a deleted account', () => {
  let fixture: Awaited<ReturnType<typeof openFixture>>;

  beforeEach(async () => {
    fixture = await openFixture('empty');
    mocks.db = fixture.db;
    mocks.manageAgentSidecar.mockReset().mockResolvedValue(undefined);
    mocks.stopMachine.mockReset().mockResolvedValue(false);
    await fixture.db
      .insert(locations)
      .values({ id: 'loc-1', name: 'repo', sshHost: '', dir: '/tmp/repo' });
    for (const id of ['deleted-on', 'other']) {
      await fixture.db
        .insert(switchServers)
        .values({ id, name: id, url: `https://${id}.example.com` });
      await fixture.db.insert(workspaces).values({ id: `ws-${id}`, serverId: id, name: id });
    }
  });

  afterEach(() => {
    fixture.close();
    mocks.db = undefined;
  });

  async function seedAgent(
    id: string,
    serverId: string,
    patch: { ownerName?: string; switchAgentId?: string | null } = {}
  ): Promise<void> {
    await fixture.db.insert(agents).values({
      id,
      locationId: 'loc-1',
      name: `${id}-name`,
      providerId: 'claude',
      workspaceId: `ws-${serverId}`,
      switchAgentId: patch.switchAgentId === undefined ? `sw-${id}` : patch.switchAgentId,
      ownerName: patch.ownerName ?? null,
    });
  }

  it('stops the agents this Console made on that server, and keeps every one of them', async () => {
    await seedAgent('mine', 'deleted-on');
    await seedAgent('loaded', 'deleted-on', { ownerName: 'A colleague' });
    await seedAgent('unlinked', 'deleted-on', { switchAgentId: null });
    await seedAgent('elsewhere', 'other');

    const result = await stopForDeletedAccount('deleted-on');

    expect(result).toEqual({ stopped: ['mine-name'], failed: [], machine: false });
    expect(mocks.manageAgentSidecar.mock.calls).toEqual([['mine', 'stop']]);
    expect(await fixture.db.select().from(agents)).toHaveLength(4);
  });

  it('says which agents could not be stopped, and still stops the rest and the machine', async () => {
    await seedAgent('a', 'deleted-on');
    await seedAgent('b', 'deleted-on');
    mocks.manageAgentSidecar.mockImplementation(async (agentId) => {
      if (agentId === 'a') throw new Error('The host build-box is unreachable.');
    });
    mocks.stopMachine.mockResolvedValue(true);

    const result = await stopForDeletedAccount('deleted-on');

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

    const result = await stopForDeletedAccount('deleted-on');

    expect(result).toEqual({ stopped: [], failed: [], machine: true });
  });
});
