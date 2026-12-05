import { beforeEach, describe, expect, it, vi } from 'vitest';

// Node has no localStorage: where the install remembers the invite was shown.
const stored = vi.hoisted(() => new Map<string, string>());
vi.stubGlobal('localStorage', {
  getItem: (key: string) => stored.get(key) ?? null,
  setItem: (key: string, value: string) => void stored.set(key, value),
});

const { beenThroughCloud, cloudInviteDue } = await import('./cloud-invite');
type Moment = Parameters<typeof cloudInviteDue>[0];

/** An install with a server, never on Switch Cloud, in a build that can reach it. */
const DUE: Moment = {
  onboardingBuilt: true,
  cloud: 'open',
  serverCount: 1,
  cloudEntry: null,
  onboardingInProgress: false,
  managedServerBusy: false,
  shownBefore: false,
  anotherNoticeThisLaunch: false,
  buddyIntroAhead: false,
  freeBetaMayOpen: false,
};

async function freshStore() {
  vi.resetModules();
  return (await import('./cloud-invite')).cloudInviteStore;
}

describe('when the Switch Cloud invite is owed', () => {
  it('is owed to someone with a server who has never been on Switch Cloud', () => {
    expect(cloudInviteDue(DUE)).toBe(true);
  });

  it('is owed where the Cloud entry was added but never onboarded on, and is signed out', () => {
    expect(cloudInviteDue({ ...DUE, cloudEntry: { connected: false, onboarded: false } })).toBe(
      true
    );
  });

  it('is never owed to someone already on Switch Cloud', () => {
    expect(cloudInviteDue({ ...DUE, cloudEntry: { connected: false, onboarded: true } })).toBe(
      false
    );
    expect(cloudInviteDue({ ...DUE, cloudEntry: { connected: true, onboarded: false } })).toBe(
      false
    );
  });

  it('waits for the Cloud entry sign-in to be checked, which may be a live one', () => {
    expect(cloudInviteDue({ ...DUE, cloudEntry: { connected: null, onboarded: false } })).toBe(
      false
    );
  });

  it('waits while a server this Console runs is starting or updating', () => {
    expect(cloudInviteDue({ ...DUE, managedServerBusy: true })).toBe(false);
  });

  it('is not owed over first run, or before the servers are read, or with none', () => {
    expect(cloudInviteDue({ ...DUE, onboardingInProgress: true })).toBe(false);
    expect(cloudInviteDue({ ...DUE, serverCount: null })).toBe(false);
    expect(cloudInviteDue({ ...DUE, serverCount: 0 })).toBe(false);
  });

  it('is not owed where this build cannot reach Switch Cloud', () => {
    for (const cloud of ['reading', 'closed', 'failed'] as const)
      expect(cloudInviteDue({ ...DUE, cloud })).toBe(false);
    expect(cloudInviteDue({ ...DUE, onboardingBuilt: false })).toBe(false);
  });

  it('is shown once per install', () => {
    expect(cloudInviteDue({ ...DUE, shownBefore: true })).toBe(false);
  });

  it('is never stacked with the switch-buddy pop-up or the Free Beta notice', () => {
    expect(cloudInviteDue({ ...DUE, buddyIntroAhead: true })).toBe(false);
    expect(cloudInviteDue({ ...DUE, freeBetaMayOpen: true })).toBe(false);
    expect(cloudInviteDue({ ...DUE, anotherNoticeThisLaunch: true })).toBe(false);
  });
});

describe('having been through Switch Cloud', () => {
  it('is signed in to its entry now, or onboarded on it before', () => {
    expect(beenThroughCloud(null)).toBe(false);
    expect(beenThroughCloud({ connected: false, onboarded: false })).toBe(false);
    expect(beenThroughCloud({ connected: null, onboarded: false })).toBe(false);
    expect(beenThroughCloud({ connected: true, onboarded: false })).toBe(true);
    expect(beenThroughCloud({ connected: false, onboarded: true })).toBe(true);
  });
});

describe('the invite store', () => {
  beforeEach(() => stored.clear());

  it('opens once, remembered for every later launch as it opens', async () => {
    const store = await freshStore();
    expect(store.shownBefore).toBe(false);

    store.show();
    expect(store.open).toBe(true);
    expect(store.shownThisLaunch).toBe(true);

    store.close();
    store.show();
    expect(store.open).toBe(false);

    const next = await freshStore();
    expect(next.shownBefore).toBe(true);
    expect(next.shownThisLaunch).toBe(false);
    next.show();
    expect(next.open).toBe(false);
  });
});
