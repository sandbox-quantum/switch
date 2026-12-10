import { beforeEach, describe, expect, it, vi } from 'vitest';

const { enrolledControllerId, fetchManagementControllers, getServer } = vi.hoisted(() => ({
  enrolledControllerId: vi.fn(),
  fetchManagementControllers: vi.fn(),
  getServer: vi.fn(),
}));

vi.mock('@main/core/embedded-controller/embedded-controllers', () => ({
  embeddedControllerService: { enrolledControllerId },
}));
vi.mock('@main/core/switch-servers/gateway-client', () => ({ fetchManagementControllers }));
vi.mock('@main/core/switch-servers/servers-store', () => ({ getServer }));
vi.mock('@main/lib/logger', () => ({ log: { warn: vi.fn() } }));

const { managedAgentLocator } = await import('./managed-agent-location');

beforeEach(() => {
  vi.clearAllMocks();
  getServer.mockResolvedValue({ id: 'srv', url: 'https://switch.example' });
  enrolledControllerId.mockResolvedValue('this-computer');
  fetchManagementControllers.mockResolvedValue([
    { id: 'cloud-box', kind: 'ec2' },
    { id: 'office-mac', kind: 'daemon' },
  ]);
});

describe('where a managed agent runs', () => {
  it('tells the person’s Switch Cloud machine from this computer and other devices', async () => {
    const locate = await managedAgentLocator('srv');
    expect(locate('cloud-box')).toBe('cloud');
    expect(locate('this-computer')).toBe('local');
    expect(locate('office-mac')).toBe('remote');
  });

  it('reads a cloud machine as remote when the machine list cannot be read', async () => {
    fetchManagementControllers.mockRejectedValue(new Error('offline'));
    const locate = await managedAgentLocator('srv');
    expect(locate('cloud-box')).toBe('remote');
    expect(locate('this-computer')).toBe('local');
  });

  it('still knows the cloud machine when this computer’s enrollment cannot be read', async () => {
    enrolledControllerId.mockRejectedValue(new Error('no db'));
    const locate = await managedAgentLocator('srv');
    expect(locate('cloud-box')).toBe('cloud');
    expect(locate('office-mac')).toBe('unknown');
  });
});
