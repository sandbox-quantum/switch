// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const rpc = vi.hoisted(() => ({
  switchServers: { freeBetaSeen: vi.fn(), markFreeBetaSeen: vi.fn() },
}));
vi.mock('@renderer/lib/ipc', () => ({ events: { on: () => () => {} }, rpc }));

const state = vi.hoisted(() => ({
  userId: 'u-0' as string | null,
  switchCloud: true,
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
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  useManagedAgents: () => ({ isPending: state.agentsPending, data: [] }),
}));
vi.mock('@renderer/features/switch-buddy/buddy-pending', () => ({
  useBuddyPending: () => state.buddyPending,
}));
vi.mock('@renderer/features/switch-buddy/buddy-intro-store', () => ({
  buddyIntroStore: { skippedThisSession: false, isAnswered: () => state.buddyAnswered },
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

const { FreeBetaDialog } = await import('@renderer/features/free-beta/free-beta-dialog');
const { freeBetaStore } = await import('@renderer/features/free-beta/free-beta');

const TITLE = 'Build your human-agent hybrid team now.';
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
      createElement(QueryClientProvider, { client }, createElement(FreeBetaDialog, { key: draws }))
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
  state.onboarding = false;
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

  it('stays shut on a server too old to record it', async () => {
    rpc.switchServers.freeBetaSeen.mockResolvedValue(null);
    await render();
    expect(shown()).toBe(false);
    expect(rpc.switchServers.markFreeBetaSeen).not.toHaveBeenCalled();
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
