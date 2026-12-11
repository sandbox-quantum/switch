import { beforeEach, describe, expect, it, vi } from 'vitest';

const { store } = vi.hoisted(() => ({
  store: { get: vi.fn(), setOrThrow: vi.fn() },
}));

vi.mock('@main/db/kv', () => ({
  KV: class {
    get = store.get;
    setOrThrow = store.setOrThrow;
  },
}));
vi.mock('@main/lib/logger', () => ({ log: { warn: vi.fn() } }));

const {
  deploymentKindOf,
  forgetServerDeploymentKind,
  loadServerDeploymentKinds,
  recordServerDeploymentKind,
  resetServerDeploymentKindsForTest,
} = await import('./server-deployment-kind');

beforeEach(() => {
  vi.clearAllMocks();
  resetServerDeploymentKindsForTest();
  store.get.mockResolvedValue(null);
  store.setOrThrow.mockResolvedValue(undefined);
});

describe('which kind of server each server said it is', () => {
  it('is kept by address, whatever way the address is written', () => {
    recordServerDeploymentKind('https://cloud.example.com/', 'switch_cloud');
    expect(deploymentKindOf('https://cloud.example.com')).toBe('switch_cloud');
    expect(store.setOrThrow).toHaveBeenCalledWith('kinds', {
      'https://cloud.example.com': 'switch_cloud',
    });
  });

  it('ignores a server that said nothing', () => {
    recordServerDeploymentKind('https://old.example.com', null);
    expect(deploymentKindOf('https://old.example.com')).toBeNull();
    expect(store.setOrThrow).not.toHaveBeenCalled();
  });

  it('is forgotten when the server is removed, so another at that address is asked afresh', () => {
    recordServerDeploymentKind('https://box.example.com', 'self_hosted');
    forgetServerDeploymentKind('https://box.example.com');
    expect(deploymentKindOf('https://box.example.com')).toBeNull();
    expect(store.setOrThrow).toHaveBeenLastCalledWith('kinds', {});
  });

  it('is read back from an earlier run, keeping only kinds it knows', async () => {
    store.get.mockResolvedValue({
      'https://cloud.example.com': 'switch_cloud',
      'https://odd.example.com': 'something_else',
    });
    await loadServerDeploymentKinds();
    expect(deploymentKindOf('https://cloud.example.com')).toBe('switch_cloud');
    expect(deploymentKindOf('https://odd.example.com')).toBeNull();
  });
});
