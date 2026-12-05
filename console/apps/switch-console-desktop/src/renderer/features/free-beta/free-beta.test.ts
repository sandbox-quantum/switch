import { beforeEach, describe, expect, it, vi } from 'vitest';

const markFreeBetaSeen = vi.hoisted(() => vi.fn());
vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { switchServers: { markFreeBetaSeen } },
}));
const warn = vi.hoisted(() => vi.fn());
vi.mock('@renderer/utils/logger', () => ({ log: { warn, info: vi.fn() } }));

const { freeBetaDue, freeBetaStore } = await import('./free-beta');
type Moment = Parameters<typeof freeBetaDue>[0];

/** On Switch Cloud, in a workspace, after first run, never shown. */
const DUE: Moment = {
  serverId: 'cloud',
  workspaceId: 'ws',
  onboardingInProgress: false,
  switchCloud: true,
  signedIn: true,
  userId: 'u-1',
  seen: false,
  buddyIntroAhead: false,
};

describe('when the Free Beta notice is owed', () => {
  it('is owed on Switch Cloud to someone never shown it', () => {
    expect(freeBetaDue(DUE)).toBe(true);
  });

  it('is not owed on a server that is not Switch Cloud', () => {
    expect(freeBetaDue({ ...DUE, switchCloud: false })).toBe(false);
  });

  it('is not owed once shown, here or in the dashboard', () => {
    expect(freeBetaDue({ ...DUE, seen: true })).toBe(false);
  });

  it('is not owed by a server too old to record it, which would show it every time', () => {
    expect(freeBetaDue({ ...DUE, seen: null })).toBe(false);
  });

  it('waits for the server to say', () => {
    expect(freeBetaDue({ ...DUE, seen: undefined })).toBe(false);
  });

  it('is not owed over first run, even behind Settings', () => {
    expect(freeBetaDue({ ...DUE, onboardingInProgress: true })).toBe(false);
  });

  it('is not owed outside a workspace, or signed out', () => {
    expect(freeBetaDue({ ...DUE, workspaceId: null })).toBe(false);
    expect(freeBetaDue({ ...DUE, serverId: null })).toBe(false);
    expect(freeBetaDue({ ...DUE, signedIn: false })).toBe(false);
  });

  it('waits until the server names the signed-in person, whose marker it is', () => {
    expect(freeBetaDue({ ...DUE, userId: null })).toBe(false);
  });

  it('waits for the switch-buddy pop-up', () => {
    expect(freeBetaDue({ ...DUE, buddyIntroAhead: true })).toBe(false);
  });
});

describe('opening the Free Beta notice', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    freeBetaStore.close();
  });

  it('records it as shown on the server as it opens, once', async () => {
    markFreeBetaSeen.mockResolvedValue(undefined);
    const recorded = vi.fn();

    freeBetaStore.open('cloud\u0000u-1', 'cloud', recorded);
    freeBetaStore.open('cloud\u0000u-1', 'cloud', recorded);

    expect(freeBetaStore.openFor).toBe('cloud\u0000u-1');
    expect(freeBetaStore.hasShown('cloud\u0000u-1')).toBe(true);
    expect(markFreeBetaSeen).toHaveBeenCalledTimes(1);
    expect(markFreeBetaSeen).toHaveBeenCalledWith('cloud');
    await vi.waitFor(() => expect(recorded).toHaveBeenCalledTimes(1));
  });

  it('logs a record the server refused, and does not open again this run', async () => {
    markFreeBetaSeen.mockRejectedValue(new Error('offline'));
    const recorded = vi.fn();

    freeBetaStore.open('cloud\u0000u-2', 'cloud', recorded);
    await vi.waitFor(() =>
      expect(warn).toHaveBeenCalledWith(
        'free beta: shown, but the server did not record it',
        expect.objectContaining({ serverId: 'cloud', error: expect.any(Error) })
      )
    );
    expect(recorded).not.toHaveBeenCalled();

    freeBetaStore.close();
    freeBetaStore.open('cloud\u0000u-2', 'cloud', recorded);
    expect(freeBetaStore.openFor).toBeNull();
    expect(markFreeBetaSeen).toHaveBeenCalledTimes(1);
  });
});
