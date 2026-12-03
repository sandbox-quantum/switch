// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import type { ChatMessage } from '../contracts/chats';
import { ChatHostProvider } from '../host';
import { ChatTimeline, type TimelineApi } from '../stores/chat-timeline-store';
import { stubChatHost } from '../testing';
import { NO_ENTRANCE } from './chat-entrance';
import { ChatTimelineView } from './chat-timeline';

afterEach(() => {
  cleanup();
});

function makeApi(): TimelineApi {
  return {
    messages: async () => ({ messages: [], hasMore: false, headSeq: 0 }),
    threadMessages: async () => [],
    upload: async () => {
      throw new Error('No uploads in this test.');
    },
    send: async () => [],
    newId: () => 'req-1',
  };
}

function systemNotice(seq: number, body: string, sentAt = new Date().toISOString()): ChatMessage {
  return {
    messageId: `m${seq}`,
    seq,
    roomId: 'room-1',
    sentAt,
    sender: { clientId: 'admin', name: '', kind: 'system', agentId: null, userId: null },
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
  };
}

describe('ChatTimelineView structured system notice formatting', () => {
  const noticeBody = [
    '🛠️ **Switch Buddy** asks to give **Stay on Track** access to a service:',
    '',
    '- use Alex’s `github` connection, access `read`',
    '- reaching `repositories: org/repo-a, org/repo-b`',
    '',
    'Nothing has changed yet. Only the owner, Alex, can make it so, by sending `!agent-change stay-on-track confirm` here within 2 minutes, or drop it with `!agent-change stay-on-track drop`; otherwise it lapses.',
  ].join('\n');

  it('renders multi-line system notices left-aligned in a bordered card', () => {
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(systemNotice(1, noticeBody));

    render(
      <ChatHostProvider host={stubChatHost()}>
        <ChatTimelineView
          serverId="s"
          timeline={timeline}
          agents={[]}
          people={[]}
          activities={[]}
          onReply={() => {}}
          entrance={NO_ENTRANCE}
        />
      </ChatHostProvider>
    );

    const card = screen.getByTestId('structured-system-notice');
    expect(card).toHaveClass('text-left');
    expect(card.textContent).toContain('!agent-change stay-on-track confirm');
  });

  it('keeps single-line system notices centered', () => {
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(systemNotice(1, 'Alex Rivera joined the room.'));

    render(
      <ChatHostProvider host={stubChatHost()}>
        <ChatTimelineView
          serverId="s"
          timeline={timeline}
          agents={[]}
          people={[]}
          activities={[]}
          onReply={() => {}}
          entrance={NO_ENTRANCE}
        />
      </ChatHostProvider>
    );

    expect(screen.queryByTestId('structured-system-notice')).not.toBeInTheDocument();
    const notice = screen.getByText('Alex Rivera joined the room.').closest('[id]');
    expect(notice).toHaveClass('text-center');
  });
});
