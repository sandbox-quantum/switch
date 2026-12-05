/**
 * Switch Cloud, offered once to an install that had servers before it: the
 * Free Beta's art and copy, "Try Switch Cloud" into the Cloud's onboarding,
 * and "Not now". Never to someone already on Switch Cloud, never over first
 * run, and never beside the switch-buddy pop-up or the Free Beta notice.
 */
import { runInAction } from 'mobx';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

const state = vi.hoisted(() => ({
  cloud: { kind: 'open', url: 'https://cloud.example.invalid' } as
    | { kind: 'open'; url: string }
    | { kind: 'closed' },
  entry: null as { connected: boolean | null; onboarded: boolean } | null,
  onboarding: false,
  buddyPending: false,
  buddyAnsweredThisSession: false,
  startCloudOnboarding: vi.fn(),
}));

vi.mock('@renderer/features/switch-servers/use-switch-cloud', () => ({
  useSwitchCloud: () => state.cloud,
}));
vi.mock('@renderer/features/switch-servers/switch-cloud-origin', () => ({
  cloudEntry: () => state.entry,
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    loaded: true,
    servers: [{ id: 'srv-1' }],
    activeServerId: 'srv-1',
  },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { idOnServerInScope: () => 'ws-1' },
}));
vi.mock('@renderer/features/onboarding/onboarding-store', () => ({
  onboardingStore: {
    get inProgress() {
      return state.onboarding;
    },
  },
}));
vi.mock('@renderer/features/onboarding/start-cloud-onboarding', () => ({
  startCloudOnboarding: state.startCloudOnboarding,
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: () => ({ switch_buddy: true, agent_management: true }),
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  useManagedAgents: () => ({ isPending: false, data: [] }),
}));
vi.mock('@renderer/features/switch-buddy/buddy-pending', () => ({
  useBuddyPending: () => state.buddyPending,
}));
vi.mock('@renderer/features/switch-buddy/buddy-intro-store', () => ({
  buddyIntroStore: {
    skippedThisSession: false,
    isAnswered: () => false,
    get answeredThisSession() {
      return state.buddyAnsweredThisSession;
    },
  },
}));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useCurrentViewId: () => 'home',
}));

import { cloudInviteStore } from '@renderer/features/free-beta/cloud-invite';
import { CloudInviteDialog } from '@renderer/features/free-beta/cloud-invite-dialog';
import { freeBetaStore } from '@renderer/features/free-beta/free-beta';
import '@renderer/index.css';

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  state.cloud = { kind: 'open', url: 'https://cloud.example.invalid' };
  state.entry = null;
  state.onboarding = false;
  state.buddyPending = false;
  state.buddyAnsweredThisSession = false;
  state.startCloudOnboarding.mockReset().mockResolvedValue(undefined);
  localStorage.clear();
  runInAction(() => {
    cloudInviteStore.open = false;
    cloudInviteStore.shownBefore = false;
    cloudInviteStore.shownThisLaunch = false;
  });
});

afterEach(async () => {
  await unmount();
});

async function unmount() {
  await act(async () => root?.unmount());
  container?.remove();
  container = null;
  root = null;
}

async function render(freeBetaMayOpen = false) {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root!.render(<CloudInviteDialog freeBetaMayOpen={freeBetaMayOpen} />));
  await act(async () => {});
}

function shown(): boolean {
  return (
    document.body.textContent?.includes('Build your human-agent hybrid team now.') === true &&
    hasButton('Try Switch Cloud')
  );
}

function hasButton(label: string): boolean {
  return [...document.body.querySelectorAll('button')].some((b) => b.textContent === label);
}

function button(label: string): HTMLButtonElement {
  const found = [...document.body.querySelectorAll('button')].find(
    (b) => b.textContent === label || b.getAttribute('aria-label') === label
  );
  if (!found) throw new Error(`no ${label} button`);
  return found;
}

describe('the Switch Cloud invite', () => {
  it("opens once, with the Free Beta's copy, for an install never on Switch Cloud", async () => {
    await render();

    expect(shown()).toBe(true);
    expect(document.body.textContent).toContain('Free Beta for Switch Cloud');
    expect(document.body.textContent).toContain('Free until 9 Mar 2027');
    expect(hasButton('Not now')).toBe(true);
    expect(localStorage.getItem('switchCloud.invite.shown')).not.toBeNull();

    await act(async () => button('Not now').click());
    expect(shown()).toBe(false);

    await unmount();
    await render();
    expect(shown()).toBe(false);
  });

  it('closes on its X, and does not open again', async () => {
    await render();
    await act(async () => button('Close').click());
    expect(shown()).toBe(false);
    expect(cloudInviteStore.shownBefore).toBe(true);
  });

  it('opens where the Cloud entry was added but never onboarded on', async () => {
    state.entry = { connected: false, onboarded: false };
    await render();
    expect(shown()).toBe(true);
  });

  it('never opens for someone already on Switch Cloud', async () => {
    state.entry = { connected: false, onboarded: true };
    await render();
    expect(shown()).toBe(false);

    state.entry = { connected: true, onboarded: false };
    await unmount();
    await render();
    expect(shown()).toBe(false);
  });

  it('never opens over first run', async () => {
    state.onboarding = true;
    await render();
    expect(shown()).toBe(false);
  });

  it('never opens where this build cannot reach Switch Cloud', async () => {
    state.cloud = { kind: 'closed' };
    await render();
    expect(shown()).toBe(false);
  });

  it('starts the Switch Cloud onboarding from Try Switch Cloud', async () => {
    await render();

    await act(async () => button('Try Switch Cloud').click());

    expect(state.startCloudOnboarding).toHaveBeenCalledTimes(1);
    expect(shown()).toBe(false);
  });

  it('stays open and says why when the Cloud cannot be reached', async () => {
    state.startCloudOnboarding.mockRejectedValue(new Error('offline'));
    await render();

    await act(async () => button('Try Switch Cloud').click());

    expect(shown()).toBe(true);
    expect(document.body.querySelector('[role="alert"]')?.textContent).toContain('offline');
  });

  it('is never stacked with the switch-buddy pop-up or the Free Beta notice', async () => {
    state.buddyPending = true;
    await render();
    expect(shown()).toBe(false);
    await unmount();

    state.buddyPending = false;
    await render(true);
    expect(shown()).toBe(false);
    await unmount();

    state.buddyAnsweredThisSession = true;
    await render();
    expect(shown()).toBe(false);
    await unmount();

    state.buddyAnsweredThisSession = false;
    freeBetaStore.record({ serverId: 'cloud', userId: 'u-1' }, 'computer', () => {});
    await render();
    expect(shown()).toBe(false);
  });
});
