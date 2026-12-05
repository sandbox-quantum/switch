// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';

const rpc = vi.hoisted(() => ({
  embeddedController: { getOverview: vi.fn(), enable: vi.fn() },
  managedAgents: { machines: vi.fn() },
}));
const toast = vi.hoisted(() => vi.fn());
const log = vi.hoisted(() => ({ info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() }));
const queryClient = vi.hoisted(() => ({ invalidateQueries: vi.fn(async () => {}) }));
const servers = vi.hoisted(() => ({ isConnected: vi.fn((_serverId: string) => true) }));
vi.mock('@renderer/lib/ipc', () => ({ rpc }));
vi.mock('@renderer/lib/hooks/use-toast', () => ({ toast }));
vi.mock('@renderer/utils/logger', () => ({ log }));
vi.mock('@renderer/lib/query-client', () => ({ queryClient }));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: servers,
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  MANAGED_AGENTS_KEY: 'managed-agents',
}));

const { OnboardingStore } = await import('@renderer/features/onboarding/onboarding-store');
const { setUpThisComputerAfterCloudFirstRun, watchCloudFirstRunEnd } =
  await import('./this-computer-after-cloud-first-run');

const end = { serverId: 'cloud', workspaceId: 'ws' };

function overview(over: { unsupportedReason?: string | null; enrollment?: unknown } = {}) {
  return { unsupportedReason: null, enrollment: null, ...over };
}

beforeEach(() => {
  localStorage.clear();
  vi.clearAllMocks();
  servers.isConnected.mockReturnValue(true);
  rpc.embeddedController.getOverview.mockResolvedValue(overview());
  rpc.embeddedController.enable.mockResolvedValue(undefined);
  rpc.managedAgents.machines.mockResolvedValue([{ id: 'cloud-box', local: null }]);
});

describe('watchCloudFirstRunEnd', () => {
  function onMeetBuddy(via: 'cloud' | 'external', workspaceId: string | null) {
    const store = new OnboardingStore();
    const onEnd = vi.fn();
    const dispose = watchCloudFirstRunEnd(store, () => workspaceId, onEnd);
    store.connected({ id: 'cloud' } as SwitchServer, via, true);
    store.goTo('meetBuddy');
    return { store, onEnd, dispose };
  }

  it('reports the workspace a Switch Cloud first run ended in on Meet switch-buddy', () => {
    const { store, onEnd, dispose } = onMeetBuddy('cloud', 'ws');
    expect(onEnd).not.toHaveBeenCalled();
    store.reset();
    expect(onEnd).toHaveBeenCalledExactlyOnceWith(end);
    dispose();
  });

  it('does not count going back from Meet switch-buddy as the end', () => {
    const { store, onEnd, dispose } = onMeetBuddy('cloud', 'ws');
    store.goTo('pickWorkspace');
    expect(onEnd).not.toHaveBeenCalled();
    dispose();
  });

  it('ignores a first run on any other server, or one that ended with no workspace', () => {
    const external = onMeetBuddy('external', 'ws');
    external.store.reset();
    expect(external.onEnd).not.toHaveBeenCalled();
    external.dispose();

    const noWorkspace = onMeetBuddy('cloud', null);
    noWorkspace.store.reset();
    expect(noWorkspace.onEnd).not.toHaveBeenCalled();
    noWorkspace.dispose();
  });

  it('ignores a first run that ended before Meet switch-buddy', () => {
    const store = new OnboardingStore();
    const onEnd = vi.fn();
    const dispose = watchCloudFirstRunEnd(store, () => 'ws', onEnd);
    store.connected({ id: 'cloud' } as SwitchServer, 'cloud', true);
    store.reset();
    expect(onEnd).not.toHaveBeenCalled();
    dispose();
  });
});

describe('setUpThisComputerAfterCloudFirstRun', () => {
  it('enables this computer for the workspace, then refreshes the devices', async () => {
    await setUpThisComputerAfterCloudFirstRun(end);
    expect(rpc.embeddedController.getOverview).toHaveBeenCalledWith(end);
    expect(rpc.embeddedController.enable).toHaveBeenCalledWith(end);
    expect(queryClient.invalidateQueries).toHaveBeenCalledWith({
      queryKey: ['managed-agents', 'cloud'],
    });
    expect(toast).not.toHaveBeenCalled();
  });

  it('does it once per server and workspace, so turning it off later sticks', async () => {
    await setUpThisComputerAfterCloudFirstRun(end);
    await setUpThisComputerAfterCloudFirstRun(end);
    expect(rpc.embeddedController.enable).toHaveBeenCalledTimes(1);

    await setUpThisComputerAfterCloudFirstRun({ serverId: 'cloud', workspaceId: 'other' });
    expect(rpc.embeddedController.enable).toHaveBeenCalledTimes(2);
  });

  it('leaves it off where this computer cannot run managed agents', async () => {
    rpc.embeddedController.getOverview.mockResolvedValue(
      overview({ unsupportedReason: 'Not on this OS.' })
    );
    await setUpThisComputerAfterCloudFirstRun(end);
    expect(rpc.embeddedController.enable).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it('leaves it off where the server runs no managed agents', async () => {
    rpc.managedAgents.machines.mockResolvedValue(null);
    await setUpThisComputerAfterCloudFirstRun(end);
    expect(rpc.embeddedController.enable).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it('does nothing when this computer is already a device', async () => {
    rpc.embeddedController.getOverview.mockResolvedValue(
      overview({ enrollment: { workspaceId: 'ws', controllerId: 'c' } })
    );
    await setUpThisComputerAfterCloudFirstRun(end);
    rpc.embeddedController.getOverview.mockResolvedValue(overview());
    rpc.managedAgents.machines.mockResolvedValue([{ id: 'me', local: { kind: 'this-computer' } }]);
    await setUpThisComputerAfterCloudFirstRun({ serverId: 'cloud', workspaceId: 'other' });
    expect(rpc.embeddedController.enable).not.toHaveBeenCalled();
  });

  it('does nothing, and keeps it for later, when the server is no longer signed in to', async () => {
    servers.isConnected.mockReturnValue(false);
    await setUpThisComputerAfterCloudFirstRun(end);
    expect(rpc.embeddedController.getOverview).not.toHaveBeenCalled();

    servers.isConnected.mockReturnValue(true);
    await setUpThisComputerAfterCloudFirstRun(end);
    expect(rpc.embeddedController.enable).toHaveBeenCalledTimes(1);
  });

  it('says so gently when it fails, with a way to try again', async () => {
    rpc.embeddedController.enable.mockRejectedValueOnce(new Error('The controller did not start.'));
    await setUpThisComputerAfterCloudFirstRun(end);

    expect(log.warn).toHaveBeenCalledOnce();
    expect(toast).toHaveBeenCalledOnce();
    const shown = toast.mock.calls[0][0];
    expect(shown.variant).toBeUndefined();
    expect(shown.title).toBe('This computer was not added to your devices');
    expect(shown.description).toMatch(/The controller did not start/);
    expect(shown.action.label).toBe('Try again');

    shown.action.onClick();
    await vi.waitFor(() => expect(rpc.embeddedController.enable).toHaveBeenCalledTimes(2));
    await vi.waitFor(() => expect(queryClient.invalidateQueries).toHaveBeenCalledOnce());
  });
});
