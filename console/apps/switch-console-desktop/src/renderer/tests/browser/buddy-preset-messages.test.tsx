import { NO_ENTRANCE } from '@switch-console/chat-ui/components/chat-entrance';
import { ChatTimelineView } from '@switch-console/chat-ui/components/chat-timeline';
import { ChatHostProvider } from '@switch-console/chat-ui/host';
import {
  BUDDY_PRESET_CHATS,
  buddyPresetChatGreeting,
} from '@switch-console/chat-ui/model/buddy-welcome-message';
import { stubChatHost } from '@switch-console/chat-ui/testing';
import type { ChatAgent, ChatMessage } from '@switch-console/switch-client/contracts/chats';
import {
  ChatTimeline,
  type TimelineApi,
} from '@switch-console/switch-client/stores/chat-timeline-store';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, expect, it } from 'vitest';
import { page } from 'vitest/browser';
import buddyAvatar from '@/assets/images/switch-buddy/avatar.png';
import '@renderer/index.css';
import { AgentAvatar } from '@renderer/lib/components/agent-avatar';

const SHOTS = '../../../../build/acceptance/buddy-presets';

let container: HTMLDivElement | null = null;
let root: Root | null = null;

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
  document.documentElement.classList.remove('emdark');
});

const buddy: ChatAgent = {
  id: 'buddy-1',
  name: 'switch-buddy-alex-rivera',
  displayName: 'Switch Buddy',
  iconUrl: buddyAvatar,
  provider: 'claude-code',
  alias: null,
  ownerName: 'Alex Rivera',
  ownedByViewer: true,
};

const api: TimelineApi = {
  messages: async () => ({ messages: [], hasMore: false, headSeq: 0 }),
  threadMessages: async () => [],
  upload: async () => {
    throw new Error('No uploads in this test.');
  },
  send: async () => [],
  press: async () => [],
  newId: () => 'req-1',
};

function openerMessage(body: string): ChatMessage {
  return {
    messageId: 'm1',
    seq: 1,
    roomId: 'room-1',
    sentAt: '2026-12-02T12:00:00Z',
    sender: {
      clientId: 'c-b',
      name: buddy.name,
      kind: 'agent',
      agentId: buddy.id,
      userId: null,
    },
    source: 'switch',
    body,
    format: null,
    threadRootId: null,
    threadReplyCount: 0,
    threadLastReplySeq: null,
    attachments: [],
    clientTxn: null,
    namedAgentIds: [],
    namedUserIds: [],
    mentions: [],
    kickoff: null,
    agentChange: null,
    agentChangeSettled: null,
    secretRequest: null,
    ui: null,
    uiAnswer: null,
    uiPress: null,
  };
}

async function renderPresetChat(name: string, body: string, dark = false) {
  if (dark) document.documentElement.classList.add('emdark');
  const timeline = new ChatTimeline('room-1', api);
  timeline.apply(openerMessage(body));
  const chats = {
    chat: (id: string) =>
      id === 'room-1'
        ? { roomId: 'room-1', name, channelType: 'direct', bridgeType: null }
        : undefined,
  } as never;

  container = document.createElement('div');
  container.className = 'bg-background p-6 text-foreground';
  container.style.width = '760px';
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <QueryClientProvider client={new QueryClient()}>
        <ChatHostProvider
          host={stubChatHost({
            AgentAvatar,
            chats,
            isOwnBuddy: (_serverId, agentId) => agentId === buddy.id,
          })}
        >
          <ChatTimelineView
            serverId="srv-1"
            timeline={timeline}
            agents={[buddy]}
            people={[]}
            activities={[]}
            onReply={() => {}}
            entrance={NO_ENTRANCE}
            direct={false}
          />
        </ChatHostProvider>
      </QueryClientProvider>
    )
  );
  await page.viewport(820, 900);
  return container;
}

it('renders all four rich Buddy preset chats in real Console CSS', async () => {
  for (const preset of BUDDY_PRESET_CHATS) {
    if (root) await act(async () => root!.unmount());
    container?.remove();
    const el = await renderPresetChat(
      preset.name,
      buddyPresetChatGreeting(preset, { agentName: buddy.name })
    );
    expect(el.querySelector(`[data-testid="buddy-preset-${preset.key}"]`)).not.toBeNull();
    await page.screenshot({ path: `${SHOTS}/${preset.key}.png`, element: el });
  }

  // Also capture dark mode on Set up rooms to verify contrast and borders.
  if (root) await act(async () => root!.unmount());
  container?.remove();
  const roomsPreset = BUDDY_PRESET_CHATS.find((preset) => preset.key === 'set-up-rooms')!;
  const darkEl = await renderPresetChat(
    roomsPreset.name,
    buddyPresetChatGreeting(roomsPreset, { agentName: buddy.name }),
    true
  );
  await page.screenshot({ path: `${SHOTS}/set-up-rooms-dark.png`, element: darkEl });
});
