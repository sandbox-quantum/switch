import { useEntranceHeld } from '@switch-console/chat-ui/components/chat-entrance';
// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, createElement, type FunctionComponent, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const rpc = vi.hoisted(() => ({
  switchServers: { freeBetaSeen: vi.fn(), markFreeBetaSeen: vi.fn() },
}));
vi.mock('@renderer/lib/ipc', () => ({ events: { on: () => () => {} }, rpc }));

const state = vi.hoisted(() => ({
  userId: 'u-0' as string | null,
  switchCloud: true,
  flagsKnown: true,
  onboarding: false,
  buddyOffered: true,
  agentsPending: false,
  buddyPending: false,
  buddyAnswered: false,
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: () => ({
    switch_cloud: state.switchCloud,
    switch_buddy: state.buddyOffered,
    agent_management: true,
  }),
  useFeatureFlagsKnown: () => state.flagsKnown,
}));
// The Switch Cloud invite is drawn from the same place, and tested with itself.
vi.mock('@renderer/features/free-beta/cloud-invite-dialog', () => ({
  CloudInviteDialog: () => null,
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  useManagedAgents: () => ({ isPending: state.agentsPending, data: [] }),
}));
vi.mock('@renderer/features/switch-buddy/buddy-pending', () => ({
  useBuddyPending: () => state.buddyPending,
}));
vi.mock('@renderer/features/switch-buddy/buddy-intro-store', () => ({
  buddyIntroStore: {
    skippedThisSession: false,
    answeredThisSession: false,
    isAnswered: () => state.buddyAnswered,
  },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    activeServerId: 'cloud',
    isConnected: () => true,
    statusFor: () => ({ user: state.userId === null ? null : { id: state.userId } }),
  },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { idOnServerInScope: () => 'ws' },
}));
vi.mock('@renderer/features/onboarding/onboarding-store', () => ({
  onboardingStore: {
    get inProgress() {
      return state.onboarding;
    },
  },
}));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useCurrentViewId: () => 'home',
}));

// Node has no localStorage: where an old server's notice is remembered.
const stored = vi.hoisted(() => new Map<string, string>());
vi.stubGlobal('localStorage', {
  getItem: (key: string) => stored.get(key) ?? null,
  setItem: (key: string, value: string) => void stored.set(key, value),
});

const { FreeBetaProvider } = await import('@renderer/features/free-beta/free-beta-dialog');
const { freeBetaStore } = await import('@renderer/features/free-beta/free-beta');
const { cloudInviteStore } = await import('@renderer/features/free-beta/cloud-invite');

// Children passed as createElement's own argument, which its typing does not see.
const Provider = FreeBetaProvider as FunctionComponent<{ mayOpen: boolean; children?: ReactNode }>;

/** What a chat opening under the notice reads: whether to hold its first messages. */
const holds: boolean[] = [];
function Chat() {
  holds.push(useEntranceHeld());
  return null;
}

const TITLE = 'Your server and your agents, always on.';
let root: Root | null = null;
let users = 0;

async function render(client = new QueryClient()): Promise<void> {
  const container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await rerender(client);
}

/** Drawn again, as the store's status changing would draw it: the mocked store is not observable. */
let draws = 0;
async function rerender(client: QueryClient): Promise<void> {
  draws += 1;
  await act(async () =>
    root!.render(
      createElement(
        QueryClientProvider,
        { client },
        createElement(Provider, { key: draws, mayOpen: true }, createElement(Chat))
      )
    )
  );
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

function shown(): boolean {
  return document.body.textContent?.includes(TITLE) ?? false;
}

beforeEach(() => {
  vi.clearAllMocks();
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  // A person of their own per test: the notice opens once per person per run.
  state.userId = `u-${++users}`;
  state.switchCloud = true;
  state.flagsKnown = true;
  state.onboarding = false;
  holds.length = 0;
  stored.clear();
  cloudInviteStore.shownThisLaunch = false;
  state.buddyOffered = true;
  state.agentsPending = false;
  state.buddyPending = false;
  state.buddyAnswered = false;
  rpc.switchServers.freeBetaSeen.mockResolvedValue(false);
  rpc.switchServers.markFreeBetaSeen.mockResolvedValue(undefined);
});

afterEach(() => {
  act(() => root?.unmount());
  root = null;
  act(() => freeBetaStore.close());
  document.body.innerHTML = '';
});

describe('the Free Beta notice', () => {
  it('opens once on Switch Cloud for someone never shown it, and records it', async () => {
    await render();

    expect(shown()).toBe(true);
    expect(document.body.textContent).toContain('Free Beta for Switch Cloud');
    expect(document.body.textContent).toContain('Free until 9 Mar 2027');
    expect(rpc.switchServers.freeBetaSeen).toHaveBeenCalledWith('cloud');
    expect(rpc.switchServers.markFreeBetaSeen).toHaveBeenCalledTimes(1);
    expect(rpc.switchServers.markFreeBetaSeen).toHaveBeenCalledWith('cloud');

    act(() => root?.unmount());
    act(() => freeBetaStore.close());
    await render();
    expect(shown()).toBe(false);
    expect(rpc.switchServers.markFreeBetaSeen).toHaveBeenCalledTimes(1);
  });

  it('stays shut, and asks nothing, on a server that is not Switch Cloud', async () => {
    state.switchCloud = false;
    await render();
    expect(shown()).toBe(false);
    expect(rpc.switchServers.freeBetaSeen).not.toHaveBeenCalled();
    expect(rpc.switchServers.markFreeBetaSeen).not.toHaveBeenCalled();
  });

  it('opens once on a server too old to record it, remembered on this computer', async () => {
    rpc.switchServers.freeBetaSeen.mockResolvedValue(null);
    await render();
    expect(shown()).toBe(true);
    expect(rpc.switchServers.markFreeBetaSeen).not.toHaveBeenCalled();

    // The next launch: nothing held in memory, only what this computer kept.
    act(() => root?.unmount());
    act(() => freeBetaStore.close());
    vi.resetModules();
    const fresh = await import('@renderer/features/free-beta/free-beta-dialog');
    const freshStore = (await import('@renderer/features/free-beta/free-beta')).freeBetaStore;
    const container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () =>
      root!.render(
        createElement(
          QueryClientProvider,
          { client: new QueryClient() },
          createElement(
            fresh.FreeBetaProvider as typeof Provider,
            { mayOpen: true },
            createElement(Chat)
          )
        )
      )
    );
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(freshStore.openFor).toBeNull();
    expect(shown()).toBe(false);
  });

  it('holds what plays under it while it may open, and lets it go once closed', async () => {
    let answer: (seen: boolean | null) => void = () => {};
    rpc.switchServers.freeBetaSeen.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const client = new QueryClient();
    await render(client);
    // Held from the first frame, while the server is still being asked.
    expect(holds[0]).toBe(true);
    expect(shown()).toBe(false);

    await act(async () => answer(null));
    await rerender(client);
    expect(shown()).toBe(true);
    expect(holds.at(-1)).toBe(true);

    act(() => freeBetaStore.close());
    await rerender(client);
    expect(shown()).toBe(false);
    expect(holds.at(-1)).toBe(false);
  });

  it('holds nothing where it will not open', async () => {
    rpc.switchServers.freeBetaSeen.mockResolvedValue(true);
    const client = new QueryClient();
    await render(client);
    await rerender(client);
    expect(holds.at(-1)).toBe(false);
  });

  it('holds while the server flags that say whether it is Switch Cloud are read', async () => {
    state.switchCloud = false;
    state.flagsKnown = false;
    await render();
    expect(holds.at(-1)).toBe(true);
    expect(rpc.switchServers.freeBetaSeen).not.toHaveBeenCalled();
  });

  it('does not open in a launch the Switch Cloud invite showed it, and records it shown', async () => {
    cloudInviteStore.shownThisLaunch = true;
    await render();
    expect(shown()).toBe(false);
    expect(holds.at(-1)).toBe(false);
    expect(rpc.switchServers.markFreeBetaSeen).toHaveBeenCalledWith('cloud');
  });

  it('opens nothing, and holds nothing, while something else holds the window', async () => {
    const container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () =>
      root!.render(
        createElement(
          QueryClientProvider,
          { client: new QueryClient() },
          createElement(Provider, { mayOpen: false }, createElement(Chat))
        )
      )
    );
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(shown()).toBe(false);
    expect(holds.every((held) => !held)).toBe(true);
  });

  it('stays shut once shown, here or in the dashboard', async () => {
    rpc.switchServers.freeBetaSeen.mockResolvedValue(true);
    await render();
    expect(shown()).toBe(false);
    expect(rpc.switchServers.markFreeBetaSeen).not.toHaveBeenCalled();
  });

  it('stays shut over first run', async () => {
    state.onboarding = true;
    await render();
    expect(shown()).toBe(false);
    expect(rpc.switchServers.freeBetaSeen).not.toHaveBeenCalled();
  });

  it('waits while the switch-buddy pop-up is up', async () => {
    state.buddyPending = true;
    await render();
    expect(shown()).toBe(false);
    expect(rpc.switchServers.markFreeBetaSeen).not.toHaveBeenCalled();
  });

  it('waits while the agents list that decides the switch-buddy pop-up is being read', async () => {
    state.agentsPending = true;
    await render();
    expect(shown()).toBe(false);
  });

  it('waits for the server to name the person, and opens once when it does', async () => {
    const person = state.userId;
    state.userId = null;
    // The record of it being shown has not landed when the person is named.
    rpc.switchServers.markFreeBetaSeen.mockReturnValue(new Promise(() => {}));
    const client = new QueryClient();
    await render(client);
    expect(shown()).toBe(false);
    expect(rpc.switchServers.freeBetaSeen).not.toHaveBeenCalled();

    state.userId = person;
    await rerender(client);
    expect(shown()).toBe(true);
    expect(rpc.switchServers.freeBetaSeen).toHaveBeenCalledTimes(1);

    act(() => freeBetaStore.close());
    await rerender(client);
    expect(shown()).toBe(false);
    expect(rpc.switchServers.markFreeBetaSeen).toHaveBeenCalledTimes(1);
  });

  it('opens once the switch-buddy pop-up has been answered', async () => {
    state.buddyPending = true;
    state.buddyAnswered = true;
    await render();
    expect(shown()).toBe(true);
  });
});
