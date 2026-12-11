import { beforeEach, describe, expect, it, vi } from 'vitest';

// Node has no localStorage: where a server too old to keep the record has this computer keep it.
const stored = vi.hoisted(() => new Map<string, string>());
vi.stubGlobal('localStorage', {
  getItem: (key: string) => stored.get(key) ?? null,
  setItem: (key: string, value: string) => void stored.set(key, value),
});

const markFreeBetaSeen = vi.hoisted(() => vi.fn());
vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { switchServers: { markFreeBetaSeen } },
}));
const warn = vi.hoisted(() => vi.fn());
vi.mock('@renderer/utils/logger', () => ({ log: { warn, info: vi.fn() } }));

const { freeBetaDue, freeBetaMayOpen, freeBetaShownByInvite, freeBetaShownHere, freeBetaStore } =
  await import('./free-beta');
type Moment = Parameters<typeof freeBetaDue>[0];

/** On Switch Cloud, in a workspace, after first run, never shown. */
const DUE: Moment = {
  serverId: 'cloud',
  workspaceId: 'ws',
  onboardingInProgress: false,
  switchCloud: true,
  flagsKnown: true,
  signedIn: true,
  userId: 'u-1',
  seen: false,
  shownOnThisComputer: false,
  buddyIntroAhead: false,
  inviteShownThisLaunch: false,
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

  it('is owed by a server too old to record it, once per person on this computer', () => {
    expect(freeBetaDue({ ...DUE, seen: null })).toBe(true);
    expect(freeBetaDue({ ...DUE, seen: null, shownOnThisComputer: true })).toBe(false);
  });

  it('is not owed in a launch the Switch Cloud invite showed it in', () => {
    expect(freeBetaDue({ ...DUE, inviteShownThisLaunch: true })).toBe(false);
    expect(freeBetaShownByInvite({ ...DUE, inviteShownThisLaunch: true })).toBe(true);
    expect(freeBetaShownByInvite(DUE)).toBe(false);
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

describe('whether the Free Beta notice may still open by itself', () => {
  it('may while owed, and while what decides it is still being read', () => {
    expect(freeBetaMayOpen(DUE)).toBe(true);
    expect(freeBetaMayOpen({ ...DUE, seen: undefined })).toBe(true);
    expect(freeBetaMayOpen({ ...DUE, switchCloud: false, flagsKnown: false })).toBe(true);
    expect(freeBetaMayOpen({ ...DUE, buddyIntroAhead: true })).toBe(true);
  });

  it('may not once it is known not to', () => {
    expect(freeBetaMayOpen({ ...DUE, seen: true })).toBe(false);
    expect(freeBetaMayOpen({ ...DUE, seen: null, shownOnThisComputer: true })).toBe(false);
    expect(freeBetaMayOpen({ ...DUE, switchCloud: false })).toBe(false);
    expect(freeBetaMayOpen({ ...DUE, onboardingInProgress: true })).toBe(false);
    expect(freeBetaMayOpen({ ...DUE, inviteShownThisLaunch: true })).toBe(false);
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

    freeBetaStore.open({ serverId: 'cloud', userId: 'u-1' }, 'server', recorded);
    freeBetaStore.open({ serverId: 'cloud', userId: 'u-1' }, 'server', recorded);

    expect(freeBetaStore.openFor).toBe('cloud\u0000u-1');
    expect(freeBetaStore.hasShown('cloud\u0000u-1')).toBe(true);
    expect(markFreeBetaSeen).toHaveBeenCalledTimes(1);
    expect(markFreeBetaSeen).toHaveBeenCalledWith('cloud');
    await vi.waitFor(() => expect(recorded).toHaveBeenCalledTimes(1));
  });

  it('logs a record the server refused, and does not open again this run', async () => {
    markFreeBetaSeen.mockRejectedValue(new Error('offline'));
    const recorded = vi.fn();

    freeBetaStore.open({ serverId: 'cloud', userId: 'u-2' }, 'server', recorded);
    await vi.waitFor(() =>
      expect(warn).toHaveBeenCalledWith(
        'free beta: shown, but the server did not record it',
        expect.objectContaining({ serverId: 'cloud', error: expect.any(Error) })
      )
    );
    expect(recorded).not.toHaveBeenCalled();

    freeBetaStore.close();
    freeBetaStore.open({ serverId: 'cloud', userId: 'u-2' }, 'server', recorded);
    expect(freeBetaStore.openFor).toBeNull();
    expect(markFreeBetaSeen).toHaveBeenCalledTimes(1);
  });

  it('remembers it on this computer, asking nothing, where the server is too old to', () => {
    stored.clear();
    expect(freeBetaShownHere('old', 'u-3')).toBe(false);

    freeBetaStore.open({ serverId: 'old', userId: 'u-3' }, 'computer', vi.fn());

    expect(freeBetaStore.openFor).toBe('old\u0000u-3');
    expect(freeBetaShownHere('old', 'u-3')).toBe(true);
    expect(freeBetaShownHere('old', 'u-4')).toBe(false);
    expect(markFreeBetaSeen).not.toHaveBeenCalled();
  });

  it('records it without opening it when the person was shown it another way', () => {
    markFreeBetaSeen.mockResolvedValue(undefined);

    freeBetaStore.record({ serverId: 'cloud', userId: 'u-5' }, 'server', vi.fn());

    expect(freeBetaStore.openFor).toBeNull();
    expect(freeBetaStore.hasShown('cloud\u0000u-5')).toBe(true);
    expect(freeBetaStore.shownThisLaunch).toBe(true);
    expect(markFreeBetaSeen).toHaveBeenCalledWith('cloud');
  });
});
