/**
 * Leaving the first run for switch-buddy's chat on Switch Cloud: the window
 * goes from the last first-run screen straight to the chat under the Free
 * Beta notice. Every state the page is drawn in on the way is recorded, so a
 * chat drawn without the notice for a moment (while the server is asked
 * whether to open it) or buddy's welcome said before the notice covers it
 * fails here. The flow is the real one, ended as switch-buddy's setting up
 * ends it; what it opens (the buddy's chat) and the pages in front of it are
 * stood in for. Someone who already has a buddy lands on Home the same way.
 */
import { ChatTimelineView } from '@switch-console/chat-ui/components/chat-timeline';
import { withChatHost } from '@switch-console/chat-ui/testing';
import type { ChatMessage } from '@switch-console/switch-client/contracts/chats';
import {
  ChatTimeline,
  type TimelineApi,
} from '@switch-console/switch-client/stores/chat-timeline-store';
import { QueryClientProvider } from '@tanstack/react-query';
import { observable, runInAction } from 'mobx';
import { observer } from 'mobx-react-lite';
import type { ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

const rpc = vi.hoisted(() => ({
  featureFlags: { current: vi.fn(), get: vi.fn() },
  switchServers: { freeBetaSeen: vi.fn(), markFreeBetaSeen: vi.fn() },
  embeddedController: { precheckProviders: vi.fn() },
}));
vi.mock('@renderer/lib/ipc', () => ({ events: { on: () => () => {} }, rpc }));
vi.mock('@renderer/features/managed-agents/use-managed-agents', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useManagedAgents: () => ({ isPending: false, data: [{ name: 'switch-buddy' }] }),
}));
vi.mock('@renderer/features/switch-buddy/buddy-pending', () => ({
  useBuddyPending: () => false,
}));
const users = vi.hoisted(() => ({ next: 0, current: 'u-0' }));
const CLOUD = vi.hoisted(() => ({
  id: 'cloud',
  name: 'Switch Cloud',
  url: 'https://cloud.example.com',
  dashboardUrl: null,
  managed: false,
  managementKind: null,
  sshHost: null,
  createdAt: '2026-01-01T00:00:00Z',
  updatedAt: '2026-01-01T00:00:00Z',
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    activeServerId: 'cloud',
    isConnected: () => true,
    statusFor: () => ({ user: { id: users.current } }),
    serverById: (id: string | null) => (id === CLOUD.id ? CLOUD : null),
    setActive: () => Promise.resolve(),
    ensureAuthConfig: () => Promise.resolve(),
    authConfigFor: () => null,
  },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  workspacesStore: { idOnServerInScope: () => 'ws', onServer: () => [] },
}));
/** Where the window was sent: the buddy's chat unless the flow sent it Home. */
const landing = vi.hoisted(() => ({ navigate: (_view: string): void => {} }));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useCurrentViewId: () => 'managedAgent',
  useNavigate: () => ({ navigate: (view: string) => landing.navigate(view) }),
}));
vi.mock('@renderer/features/free-beta/cloud-invite-dialog', () => ({
  CloudInviteDialog: () => null,
}));
vi.mock('@renderer/features/switch-servers/use-switch-cloud', () => ({
  useSwitchCloud: () => ({ kind: 'closed' }),
}));
vi.mock('@renderer/lib/telemetry/report', () => ({ report: () => {} }));
// What the server asks in front of Meet switch-buddy has its own tests.
vi.mock('@renderer/features/onboarding/server-steps', () => ({
  useLicenseAcceptedHere: () => true,
  ServerSteps: ({ children }: { children: ReactNode }) => <>{children}</>,
}));
/** Setting switch-buddy up, at its end: buddy made, "Everything is set up" on screen. */
const step = vi.hoisted(() => ({
  created: null as ((agent: { agentId: string; name: string }) => void) | null,
  hasBuddy: null as (() => void) | null,
}));
vi.mock('@renderer/features/switch-buddy/buddy-step', () => ({
  BuddyStep: (props: {
    onCreated: (agent: { agentId: string; name: string }) => void;
    onHasBuddy: () => void;
  }) => {
    step.created = props.onCreated;
    step.hasBuddy = props.onHasBuddy;
    return <p data-testid="first-run">{"Everything is set up, let's start!"}</p>;
  },
}));
const openBuddyAfterOnboarding = vi.hoisted(() => vi.fn());
vi.mock('@renderer/features/switch-buddy/open-buddy', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  openBuddyAfterOnboarding,
}));

import { freeBetaStore } from '@renderer/features/free-beta/free-beta';
import { FreeBetaProvider } from '@renderer/features/free-beta/free-beta-dialog';
import { OnboardingFlow } from '@renderer/features/onboarding/onboarding-flow';
import { onboardingStore } from '@renderer/features/onboarding/onboarding-store';
import { queryClient } from '@renderer/lib/query-client';
import { allFeatureFlagsOff } from '@shared/core/feature-flags/feature-flags';
import '@renderer/index.css';

const FLAGS = {
  ...allFeatureFlagsOff(),
  switch_cloud: true,
  switch_buddy: true,
  agent_management: true,
};
const WELCOME = "Hey Louis 👋\n\nI'm your personal assistant for everything Switch Rooms.";
const TITLE = 'Your server and your agents, always on.';

function welcome(): ChatTimeline {
  const timeline = new ChatTimeline('room-1', {} as TimelineApi);
  const message: ChatMessage = {
    messageId: 'm1',
    seq: 1,
    roomId: 'room-1',
    sentAt: '2026-01-01T00:00:00Z',
    sender: {
      clientId: 'c',
      name: 'switch-buddy',
      kind: 'agent',
      agentId: 'buddy',
      userId: null,
    },
    source: 'console',
    body: WELCOME,
    format: null,
    threadRootId: null,
    attachments: [],
    clientTxn: null,
    namedAgentIds: [],
    namedUserIds: [],
    mentions: [],
    threadReplyCount: 0,
    threadLastReplySeq: null,
    kickoff: null,
    agentChange: null,
    agentChangeSettled: null,
    secretRequest: null,
    ui: null,
    uiAnswer: null,
    uiPress: null,
  };
  timeline.apply(message);
  return timeline;
}

const sent = observable.box<string | null>(null);
landing.navigate = (view: string) => runInAction(() => sent.set(view));

/** The window as the shell draws it: the first-run pages while they are going, else the app. */
const Window = observer(function Window() {
  if (onboardingStore.inProgress) return <OnboardingFlow />;
  if (sent.get() === 'server')
    return (
      <FreeBetaProvider mayOpen>
        <div data-testid="home">Home</div>
      </FreeBetaProvider>
    );
  return (
    <FreeBetaProvider mayOpen>
      <div data-testid="chat">
        {withChatHost(
          <ChatTimelineView
            serverId="cloud"
            timeline={welcome()}
            agents={[]}
            people={[]}
            activities={[]}
            onReply={() => {}}
            entrance={{ firstAgent: true, firstOwn: false, typed: true }}
            direct={false}
          />
        )}
      </div>
    </FreeBetaProvider>
  );
});

/** What the page shows, by what a person would call it. */
function view(): string {
  if (document.querySelector('[data-testid="first-run"]')) return 'first run';
  if (document.querySelector('[data-testid="home"]'))
    return document.body.textContent?.includes(TITLE) ? 'home under the notice' : 'home alone';
  const chat = document.querySelector('[data-testid="chat"]');
  if (!chat) return 'blank';
  if (chat.textContent?.includes('Hey')) return 'welcome said';
  return document.body.textContent?.includes(TITLE) ? 'chat under the notice' : 'chat alone';
}

/**
 * Every state the page is drawn in: read after each change to it, which is
 * as often as it can be painted.
 */
function recordViews(): { views: string[]; stop: () => void } {
  const views = [view()];
  const observer = new MutationObserver(() => {
    const now = view();
    if (views.at(-1) !== now) views.push(now);
  });
  observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  return { views, stop: () => observer.disconnect() };
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  // React schedules the landing as the app does, after paint where it
  // would, rather than flushing it all at once inside act.
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = false;
  users.current = `u-${++users.next}`;
  queryClient.clear();
  freeBetaStore.close();
  rpc.featureFlags.current.mockResolvedValue({ success: true, data: { flags: FLAGS } });
  rpc.featureFlags.get.mockResolvedValue({
    success: true,
    data: { flags: FLAGS, fetchedAt: 1, error: null },
  });
  rpc.switchServers.freeBetaSeen.mockReset();
  rpc.switchServers.markFreeBetaSeen.mockReset().mockResolvedValue(undefined);
  openBuddyAfterOnboarding.mockReset().mockResolvedValue(undefined);
  step.created = null;
  step.hasBuddy = null;
  runInAction(() => sent.set(null));
  onboardingStore.reset();
  onboardingStore.connected(CLOUD, 'cloud', true);
  onboardingStore.goTo('meetBuddy');
});

afterEach(() => {
  root?.unmount();
  container?.remove();
  container = null;
  root = null;
  onboardingStore.reset();
});

async function onLastStep(): Promise<void> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  root.render(
    <QueryClientProvider client={queryClient}>
      <Window />
    </QueryClientProvider>
  );
  await vi.waitFor(() => expect(view()).toBe('first run'));
}

/** switch-buddy is made: its setting up ends the flow, as it does once buddy has said so. */
function buddyMade(): void {
  step.created!({ agentId: 'buddy', name: 'switch-buddy' });
}

/** The server answers whether the notice was seen after a network's delay. */
function answerAfter(ms: number, seen: boolean | null): void {
  rpc.switchServers.freeBetaSeen.mockImplementation(
    () => new Promise((resolve) => setTimeout(() => resolve(seen), ms))
  );
}

describe('leaving the first run for the chat on Switch Cloud', () => {
  it('goes straight to the chat under the Free Beta notice', async () => {
    answerAfter(120, false);
    await onLastStep();
    const recording = recordViews();

    buddyMade();

    await vi.waitFor(() => expect(view()).toBe('chat under the notice'));
    // Long enough for a late notice, or a welcome let go, to show.
    await new Promise((resolve) => setTimeout(resolve, 300));
    recording.stop();
    expect(recording.views).toEqual(['first run', 'chat under the notice']);
    expect(openBuddyAfterOnboarding).toHaveBeenCalledWith('cloud', {
      agentId: 'buddy',
      name: 'switch-buddy',
    });
  });

  it('goes straight to the chat on a server too old to keep the marker', async () => {
    answerAfter(120, null);
    await onLastStep();
    const recording = recordViews();

    buddyMade();

    await vi.waitFor(() => expect(view()).toBe('chat under the notice'));
    await new Promise((resolve) => setTimeout(resolve, 300));
    recording.stop();
    expect(recording.views).toEqual(['first run', 'chat under the notice']);
  });

  it('goes straight to the chat, its welcome said, when the notice was seen', async () => {
    answerAfter(120, true);
    await onLastStep();
    const recording = recordViews();

    buddyMade();

    await vi.waitFor(() => expect(view()).toBe('welcome said'));
    await new Promise((resolve) => setTimeout(resolve, 300));
    recording.stop();
    expect(recording.views).toEqual(['first run', 'welcome said']);
    expect(document.body.textContent).not.toContain(TITLE);
  });

  it('holds the welcome while it asks again, when the read before landing failed', async () => {
    answerAfter(120, false);
    rpc.switchServers.freeBetaSeen.mockRejectedValueOnce(new Error('offline'));
    await onLastStep();
    const recording = recordViews();

    buddyMade();

    await vi.waitFor(() => expect(view()).toBe('chat under the notice'));
    recording.stop();
    // Asked again there, the chat held meanwhile: never said under the notice.
    expect(recording.views).not.toContain('welcome said');
    expect(rpc.switchServers.freeBetaSeen).toHaveBeenCalledTimes(2);
  });
});

describe('leaving the first run with a buddy made before, on Switch Cloud', () => {
  it('goes straight to Home under the Free Beta notice', async () => {
    answerAfter(120, false);
    await onLastStep();
    const recording = recordViews();

    step.hasBuddy!();

    await vi.waitFor(() => expect(view()).toBe('home under the notice'));
    await new Promise((resolve) => setTimeout(resolve, 300));
    recording.stop();
    expect(recording.views).toEqual(['first run', 'home under the notice']);
    expect(openBuddyAfterOnboarding).not.toHaveBeenCalled();
  });

  it('goes straight to Home alone when the notice was seen', async () => {
    answerAfter(120, true);
    await onLastStep();
    const recording = recordViews();

    step.hasBuddy!();

    await vi.waitFor(() => expect(view()).toBe('home alone'));
    await new Promise((resolve) => setTimeout(resolve, 300));
    recording.stop();
    expect(recording.views).toEqual(['first run', 'home alone']);
  });
});
