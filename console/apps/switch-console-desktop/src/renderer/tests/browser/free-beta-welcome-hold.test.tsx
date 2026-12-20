/**
 * switch-buddy's welcome on arriving from first run, under the Free Beta
 * notice that may open then: held off screen while the notice opens and is
 * up, then said a paragraph at a time once it is closed, as the dashboard
 * does; said that way too when no notice opens. Only a Welcome! chat made on
 * arriving is said that way: one the person already has (the dashboard's) is
 * drawn as it is, its welcome never said a second time.
 */
import { useChatEntrance } from '@switch-console/chat-ui/components/chat-entrance';
import { ChatTimelineView } from '@switch-console/chat-ui/components/chat-timeline';
import { withChatHost } from '@switch-console/chat-ui/testing';
import type { ChatMessage } from '@switch-console/switch-client/contracts/chats';
import {
  ChatTimeline,
  type TimelineApi,
} from '@switch-console/switch-client/stores/chat-timeline-store';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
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

const rpc = vi.hoisted(() => ({
  switchServers: { freeBetaSeen: vi.fn(), markFreeBetaSeen: vi.fn() },
  chats: { list: vi.fn(), create: vi.fn() },
}));
vi.mock('@renderer/lib/ipc', () => ({ events: { on: () => () => {} }, rpc }));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: () => ({ switch_cloud: true, switch_buddy: true, agent_management: true }),
  useFeatureFlagsKnown: () => true,
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  useManagedAgents: () => ({ isPending: false, data: [{ name: 'switch-buddy' }] }),
}));
vi.mock('@renderer/features/switch-buddy/buddy-pending', () => ({
  useBuddyPending: () => false,
}));
const users = vi.hoisted(() => ({ next: 0, current: 'u-0' }));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    activeServerId: 'cloud',
    isConnected: () => true,
    statusFor: () => ({ user: { id: users.current } }),
  },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { idOnServerInScope: () => 'ws' },
}));
vi.mock('@renderer/features/onboarding/onboarding-store', () => ({
  onboardingStore: { inProgress: false },
}));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useCurrentViewId: () => 'managedAgent',
}));
vi.mock('@renderer/features/free-beta/cloud-invite-dialog', () => ({
  CloudInviteDialog: () => null,
}));
vi.mock('@renderer/features/chats/stores/chats', () => ({
  chatsStore: { add: () => {} },
  chatTitler: { created: () => {} },
}));
vi.mock('@renderer/lib/stores/app-state', () => ({
  appState: { navigation: { navigate: () => {} } },
}));

import { FreeBetaProvider } from '@renderer/features/free-beta/free-beta-dialog';
import { openBuddyAfterOnboarding } from '@renderer/features/switch-buddy/open-buddy';
import '@renderer/index.css';

const FIRST = 'Hey Louis 👋';
const LAST = "Let's get you connected to a messaging app first.";
const WELCOME = `${FIRST}\n\nI'm your personal assistant for everything Switch Rooms.\n\n${LAST}`;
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

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  users.current = `u-${++users.next}`;
  rpc.chats.list.mockReset();
  rpc.chats.create.mockReset();
  rpc.switchServers.freeBetaSeen.mockReset();
  rpc.switchServers.markFreeBetaSeen.mockReset().mockResolvedValue(undefined);
});

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
  container = null;
  root = null;
});

/** The Welcome! chat as it opens: its entrance as the first run's end asked for it. */
function OpenedChat() {
  return (
    <ChatTimelineView
      serverId="cloud"
      timeline={welcome()}
      agents={[]}
      people={[]}
      activities={[]}
      onReply={() => {}}
      entrance={useChatEntrance('room-1')}
      direct={false}
    />
  );
}

/**
 * Lands in the chat. Without `opened`, as arriving from first run asks for
 * its welcome; with it, after the first run's end has opened the chat.
 */
async function land(opened = false): Promise<void> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <QueryClientProvider client={new QueryClient()}>
        <FreeBetaProvider mayOpen>
          {withChatHost(
            opened ? (
              <OpenedChat />
            ) : (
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
            )
          )}
        </FreeBetaProvider>
      </QueryClientProvider>
    )
  );
}

const WELCOME_CHAT = {
  roomId: 'room-1',
  name: 'Welcome!',
  channelType: 'direct',
  bridgeType: null,
  agents: [{ id: 'buddy' }],
};

function chatText(): string {
  return container?.textContent ?? '';
}

describe("switch-buddy's welcome under the Free Beta notice", () => {
  it('is held while the notice opens and is up, then said a paragraph at a time', async () => {
    let answer: (seen: boolean | null) => void = () => {};
    rpc.switchServers.freeBetaSeen.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    await land();
    // The server is still being asked whether to open it: nothing yet.
    expect(chatText()).not.toContain('Hey');

    // An older server, which keeps no record: the notice opens all the same.
    await act(async () => answer(null));
    await vi.waitFor(() => expect(document.body.textContent).toContain(TITLE));
    expect(chatText()).not.toContain('Hey');

    const close = document.body.querySelector<HTMLButtonElement>('button[aria-label="Close"]');
    await act(async () => close!.click());
    await vi.waitFor(() => expect(document.body.textContent).not.toContain(TITLE));

    await vi.waitFor(() => expect(chatText()).toContain('Hey'));
    expect(chatText()).not.toContain(LAST);
    await vi.waitFor(() => expect(chatText()).toContain(LAST), { timeout: 15_000 });
  });

  it('is said a paragraph at a time when the notice does not open', async () => {
    rpc.switchServers.freeBetaSeen.mockResolvedValue(true);
    await land();

    await vi.waitFor(() => expect(chatText()).toContain('Hey'));
    expect(document.body.textContent).not.toContain(TITLE);
    expect(chatText()).not.toContain(LAST);
    await vi.waitFor(() => expect(chatText()).toContain(LAST), { timeout: 15_000 });
  });
});

describe('arriving from first run in a Welcome! chat', () => {
  /** Every text the chat shows, read after each change to it. */
  function recordText(): { seen: string[]; stop: () => void } {
    const seen: string[] = [];
    const observer = new MutationObserver(() => {
      const now = chatText();
      if (seen.at(-1) !== now) seen.push(now);
    });
    observer.observe(container!, { childList: true, subtree: true, characterData: true });
    return { seen, stop: () => observer.disconnect() };
  }

  it('draws the welcome the person already has as it is, once the notice is closed', async () => {
    rpc.chats.list.mockResolvedValue([WELCOME_CHAT]);
    rpc.switchServers.freeBetaSeen.mockResolvedValue(false);

    await openBuddyAfterOnboarding('cloud', { agentId: 'buddy', name: 'switch-buddy' });
    expect(rpc.chats.create).not.toHaveBeenCalled();
    await land(true);
    await vi.waitFor(() => expect(document.body.textContent).toContain(TITLE));
    const recording = recordText();
    const close = document.body.querySelector<HTMLButtonElement>('button[aria-label="Close"]');
    await act(async () => close!.click());
    await vi.waitFor(() => expect(document.body.textContent).not.toContain(TITLE));
    await new Promise((resolve) => setTimeout(resolve, 300));
    recording.stop();

    // Never part of it: the whole welcome, as it was, the whole time.
    expect(chatText()).toContain(LAST);
    for (const text of recording.seen.filter((each) => each.includes('Hey')))
      expect(text).toContain(LAST);
  });

  it('draws the welcome the person already has as it is when the notice does not open', async () => {
    rpc.chats.list.mockResolvedValue([WELCOME_CHAT]);
    rpc.switchServers.freeBetaSeen.mockResolvedValue(true);

    await openBuddyAfterOnboarding('cloud', { agentId: 'buddy', name: 'switch-buddy' });
    await land(true);

    expect(chatText()).toContain(FIRST);
    expect(chatText()).toContain(LAST);
  });

  it('says the welcome of the chat it makes a paragraph at a time', async () => {
    rpc.chats.list.mockResolvedValue([]);
    rpc.chats.create.mockImplementation((params: { name: string }) =>
      Promise.resolve(
        params.name === 'Welcome!' ? WELCOME_CHAT : { ...WELCOME_CHAT, roomId: `r-${params.name}` }
      )
    );
    rpc.switchServers.freeBetaSeen.mockResolvedValue(true);

    await openBuddyAfterOnboarding('cloud', { agentId: 'buddy', name: 'switch-buddy' });
    await land(true);

    await vi.waitFor(() => expect(chatText()).toContain('Hey'));
    expect(chatText()).not.toContain(LAST);
    await vi.waitFor(() => expect(chatText()).toContain(LAST), { timeout: 15_000 });
  });
});
