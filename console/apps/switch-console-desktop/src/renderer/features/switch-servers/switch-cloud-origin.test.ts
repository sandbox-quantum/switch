import { describe, expect, it, vi } from 'vitest';

const switchCloud = vi.hoisted(() => vi.fn(async () => ({ url: 'https://cloud.example.com' })));
const servers = vi.hoisted(() => ({
  list: [] as { id: string; url: string }[],
  statuses: new Map<string, { connected: boolean }>(),
}));
const workspaces = vi.hoisted(() => [] as { serverId: string; tenantId: string | null }[]);

vi.mock('@renderer/lib/ipc', () => ({ rpc: { switchServers: { switchCloud } } }));
vi.mock('@renderer/utils/logger', () => ({ log: { error: vi.fn() } }));
vi.mock('./switch-servers-store', () => ({
  switchServersStore: {
    get servers() {
      return servers.list;
    },
    statusFor: (id: string) => servers.statuses.get(id) ?? null,
    isConnected: (id: string) => servers.statuses.get(id)?.connected ?? false,
  },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: {
    onServer: (serverId: string) => workspaces.filter((w) => w.serverId === serverId),
  },
}));

const { cloudEntry, cloudOnboardingDone, isSwitchCloudServer, loadSwitchCloudOrigin } =
  await import('./switch-cloud-origin');

describe('isSwitchCloudServer', () => {
  it('recognises the Cloud by its one address', async () => {
    await loadSwitchCloudOrigin();

    expect(isSwitchCloudServer({ url: 'https://cloud.example.com' })).toBe(true);
    expect(isSwitchCloudServer({ url: 'https://CLOUD.example.com/' })).toBe(true);
    expect(isSwitchCloudServer({ url: 'https://switch.example.com' })).toBe(false);
  });
});

describe("the Switch Cloud entry's onboarding", () => {
  it('is done once a workspace there was matched to a membership', () => {
    expect(cloudOnboardingDone([])).toBe(false);
    expect(cloudOnboardingDone([{ tenantId: null }])).toBe(false);
    expect(cloudOnboardingDone([{ tenantId: null }, { tenantId: 't-1' }])).toBe(true);
  });

  it('is read off the entry for the build’s Cloud, signed in or not', async () => {
    await loadSwitchCloudOrigin();
    servers.list = [{ id: 'srv-1', url: 'https://switch.example.com' }];
    expect(cloudEntry()).toBeNull();

    servers.list.push({ id: 'cloud', url: 'https://cloud.example.com' });
    workspaces.push({ serverId: 'cloud', tenantId: null });
    expect(cloudEntry()).toEqual({ connected: null, onboarded: false });

    servers.statuses.set('cloud', { connected: false });
    workspaces.push({ serverId: 'cloud', tenantId: 't-1' });
    expect(cloudEntry()).toEqual({ connected: false, onboarded: true });
  });
});
