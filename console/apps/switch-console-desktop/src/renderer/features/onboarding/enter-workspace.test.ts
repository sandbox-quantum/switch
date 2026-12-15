import { beforeEach, describe, expect, it, vi } from 'vitest';

const setActive = vi.hoisted(() => vi.fn());
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { setActive },
}));
const warmCloudMachine = vi.hoisted(() => vi.fn());
vi.mock('@renderer/features/switch-servers/warm-cloud-machine', () => ({ warmCloudMachine }));

const { enterFirstRunWorkspace } = await import('./enter-workspace');

beforeEach(() => {
  vi.clearAllMocks();
  setActive.mockResolvedValue(undefined);
  warmCloudMachine.mockResolvedValue(undefined);
});

describe('entering the workspace first run created or picked', () => {
  it('moves the window into it, then starts the cloud machine there', async () => {
    const order: string[] = [];
    setActive.mockImplementation(async () => void order.push('setActive'));
    warmCloudMachine.mockImplementation(async () => void order.push('warm'));

    await enterFirstRunWorkspace('cloud', 'ws-1');

    expect(setActive).toHaveBeenCalledWith('ws-1');
    expect(warmCloudMachine).toHaveBeenCalledWith('cloud');
    expect(order).toEqual(['setActive', 'warm']);
  });

  it('starts no machine, and raises, when the window could not be moved', async () => {
    setActive.mockRejectedValue(new Error('no such workspace'));
    await expect(enterFirstRunWorkspace('cloud', 'ws-1')).rejects.toThrow('no such workspace');
    expect(warmCloudMachine).not.toHaveBeenCalled();
  });
});
