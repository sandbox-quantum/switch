import { beforeEach, describe, expect, it, vi } from 'vitest';
import { RpcError } from '@shared/lib/ipc/rpc-error';

const rpc = vi.hoisted(() => ({
  featureFlags: { current: vi.fn() },
  switchServers: { cloudMachines: vi.fn(), ensureCloudMachine: vi.fn() },
}));
vi.mock('@renderer/lib/ipc', () => ({ events: { on: () => () => {} }, rpc }));

const state = vi.hoisted(() => ({
  cloudServerId: 'cloud' as string | null,
  withoutMembership: [] as string[],
  workspaces: [] as {
    id: string;
    serverId: string;
    tenantId: string | null;
    role: string | null;
  }[],
}));
vi.mock('./switch-cloud-origin', () => ({
  loadSwitchCloudOrigin: async () => {},
  managedCloudServerId: () => state.cloudServerId,
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: {
    hasNoMembership: (serverId: string) => state.withoutMembership.includes(serverId),
    onServer: (serverId: string) => state.workspaces.filter((w) => w.serverId === serverId),
  },
}));
const warn = vi.hoisted(() => vi.fn());
vi.mock('@renderer/utils/logger', () => ({ log: { warn, info: vi.fn(), error: vi.fn() } }));
const toast = vi.hoisted(() => vi.fn());
vi.mock('@renderer/lib/hooks/use-toast', () => ({ toast }));

const { warmCloudMachine } = await import('./warm-cloud-machine');

const MEMBER = { id: 'ws', serverId: 'cloud', tenantId: 't-1', role: 'member' };

function machine(desired_state: 'running' | 'stopped' | 'retained') {
  return { machine_id: 'm', desired_state };
}

beforeEach(() => {
  vi.clearAllMocks();
  state.cloudServerId = 'cloud';
  state.withoutMembership = [];
  state.workspaces = [MEMBER];
  rpc.featureFlags.current.mockResolvedValue({
    success: true,
    data: { flags: { hosted_agents: true } },
  });
  rpc.switchServers.cloudMachines.mockResolvedValue([]);
  rpc.switchServers.ensureCloudMachine.mockResolvedValue(machine('running'));
});

describe('warming the cloud machine ahead of time', () => {
  it('starts one for an account in a workspace that has none', async () => {
    await warmCloudMachine('cloud');
    expect(rpc.switchServers.ensureCloudMachine).toHaveBeenCalledWith('cloud');
  });

  it('asks nothing while the account is in no workspace', async () => {
    state.withoutMembership = ['cloud'];
    state.workspaces = [{ ...MEMBER, tenantId: null, role: null }];
    await warmCloudMachine('cloud');
    expect(rpc.featureFlags.current).not.toHaveBeenCalled();
    expect(rpc.switchServers.ensureCloudMachine).not.toHaveBeenCalled();
  });

  it('asks nothing when the only workspace is one the account was removed from', async () => {
    state.workspaces = [{ ...MEMBER, role: null }];
    await warmCloudMachine('cloud');
    expect(rpc.switchServers.ensureCloudMachine).not.toHaveBeenCalled();
  });

  it('asks nothing of a server that is not Switch Cloud', async () => {
    state.workspaces = [{ ...MEMBER, serverId: 'other' }];
    await warmCloudMachine('other');
    expect(rpc.switchServers.ensureCloudMachine).not.toHaveBeenCalled();
  });

  it('asks nothing when the server turns cloud machines off', async () => {
    rpc.featureFlags.current.mockResolvedValue({
      success: true,
      data: { flags: { hosted_agents: false } },
    });
    await warmCloudMachine('cloud');
    expect(rpc.switchServers.cloudMachines).not.toHaveBeenCalled();
    expect(rpc.switchServers.ensureCloudMachine).not.toHaveBeenCalled();
  });

  it('leaves a machine the account already has alone', async () => {
    rpc.switchServers.cloudMachines.mockResolvedValue([machine('stopped')]);
    await warmCloudMachine('cloud');
    expect(rpc.switchServers.ensureCloudMachine).not.toHaveBeenCalled();
  });

  it('brings back a machine that was put away', async () => {
    rpc.switchServers.cloudMachines.mockResolvedValue([machine('retained')]);
    await warmCloudMachine('cloud');
    expect(rpc.switchServers.ensureCloudMachine).toHaveBeenCalledWith('cloud');
  });

  it('logs a refusal as a warning rather than showing it', async () => {
    rpc.switchServers.ensureCloudMachine.mockRejectedValue(
      new RpcError({
        __switchConsoleRpcError: true,
        code: 'GatewayError',
        message: 'Your account belongs to no workspace.',
      })
    );
    await expect(warmCloudMachine('cloud')).resolves.toBeUndefined();
    expect(warn).toHaveBeenCalledWith(
      'cloud machine: could not start it ahead of time',
      expect.objectContaining({ serverId: 'cloud' })
    );
    expect(toast).not.toHaveBeenCalled();
  });

  it('says nothing of the cloud box limit, which the new-agent form explains', async () => {
    rpc.switchServers.ensureCloudMachine.mockRejectedValue(
      new RpcError({
        __switchConsoleRpcError: true,
        code: 'CloudBoxesFullError',
        message: 'You have reached your cloud box limit.',
      })
    );
    await warmCloudMachine('cloud');
    expect(warn).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it('shares one warm-up between callers that arrive together', async () => {
    await Promise.all([warmCloudMachine('cloud'), warmCloudMachine('cloud')]);
    expect(rpc.switchServers.ensureCloudMachine).toHaveBeenCalledTimes(1);
  });
});
