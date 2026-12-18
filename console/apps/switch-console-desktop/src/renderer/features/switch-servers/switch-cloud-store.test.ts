import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';

const switchCloud = vi.hoisted(() => vi.fn());
const logError = vi.hoisted(() => vi.fn());

vi.mock('@renderer/lib/ipc', () => ({ rpc: { switchServers: { switchCloud } } }));
vi.mock('@renderer/utils/logger', () => ({ log: { error: logError } }));

function server(url: string): SwitchServer {
  return {
    id: 'srv',
    name: 'srv',
    url,
    dashboardUrl: null,
    managed: false,
    managementKind: null,
    sshHost: null,
    createdAt: '',
    updatedAt: '',
  };
}

/** A fresh store per test: it reads the configuration once for its lifetime. */
async function freshStore() {
  vi.resetModules();
  return import('./switch-cloud-store');
}

beforeEach(() => {
  switchCloud.mockReset();
  logError.mockReset();
});

describe('the Switch Cloud store', () => {
  it('marks the server at the Cloud’s origin, once the origin is read', async () => {
    switchCloud.mockResolvedValue({ url: 'https://cloud.example.invalid' });
    const { isSwitchCloudServer, switchCloudStore } = await freshStore();

    await switchCloudStore.load();

    expect(switchCloudStore.availability).toEqual({
      kind: 'open',
      url: 'https://cloud.example.invalid',
    });
    expect(isSwitchCloudServer(server('https://cloud.example.invalid'))).toBe(true);
    expect(isSwitchCloudServer(server('https://other.example.invalid'))).toBe(false);
  });

  it('is closed, not failed, for a build that names no Cloud', async () => {
    switchCloud.mockResolvedValue(null);
    const { switchCloudStore } = await freshStore();

    await switchCloudStore.load();

    expect(switchCloudStore.availability).toEqual({ kind: 'closed' });
    expect(logError).not.toHaveBeenCalled();
  });

  it('keeps a configuration it could not read as failed, and logs it', async () => {
    switchCloud.mockRejectedValue(new Error('SWITCH_CLOUD_URL is not a URL: cloud'));
    const { isSwitchCloudServer, switchCloudStore } = await freshStore();

    await switchCloudStore.load();

    const availability = switchCloudStore.availability;
    expect(availability.kind).toBe('failed');
    expect(
      availability.kind === 'failed' && `${availability.headline} ${availability.detail}`
    ).toContain('SWITCH_CLOUD_URL is not a URL: cloud');
    expect(logError).toHaveBeenCalledOnce();
    expect(isSwitchCloudServer(server('https://cloud.example.invalid'))).toBe(false);
  });

  it('reads the configuration once, however many ask', async () => {
    switchCloud.mockResolvedValue(null);
    const { switchCloudStore } = await freshStore();

    void switchCloudStore.origin;
    await Promise.all([switchCloudStore.load(), switchCloudStore.load()]);

    expect(switchCloud).toHaveBeenCalledOnce();
  });
});
