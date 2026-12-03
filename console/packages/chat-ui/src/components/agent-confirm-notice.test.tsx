// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '../contracts/chats';
import { ChatHostProvider } from '../host';
import { ChatTimeline, type TimelineApi } from '../stores/chat-timeline-store';
import { stubChatHost } from '../testing';
import { NO_ENTRANCE } from './chat-entrance';
import { ChatTimelineView } from './chat-timeline';

afterEach(() => {
  cleanup();
});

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

describe('ChatTimelineView agent confirmation notice card', () => {
  const noticeBody = [
    '🛠️ **Switch Buddy** asks to give **Stay on Track** access to a service:',
    '',
    '- use Alex’s `github` connection, access `read`',
    '- reaching `repositories: org/repo-a, org/repo-b`',
    '',
    'Nothing has changed yet. Only the owner, Alex, can make it so, by sending `!agent-change stay-on-track confirm` here within 2 minutes, or drop it with `!agent-change stay-on-track drop`; otherwise it lapses.',
  ].join('\n');

  it('renders left-aligned with Confirm and Drop buttons and sends the confirm command on click', async () => {
    const send = vi.fn().mockResolvedValue([]);
    const api: TimelineApi = {
      messages: async () => ({ messages: [], hasMore: false, headSeq: 0 }),
      threadMessages: async () => [],
      upload: async () => {
        throw new Error('No uploads in this test.');
      },
      send,
      newId: () => 'req-1',
    };
    const timeline = new ChatTimeline('room-1', api);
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

    const card = screen.getByTestId('agent-confirm-notice');
    expect(card).toHaveClass('text-left');
    expect(screen.getByRole('button', { name: 'Confirm' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Drop' })).toBeEnabled();

    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    await waitFor(() => {
      expect(send).toHaveBeenCalledTimes(1);
    });
    expect(send.mock.calls[0]?.[1]?.body).toBe('!agent-change stay-on-track confirm');
  });

  it('hides Confirm and Drop buttons once a later message resolves the request', () => {
    const api: TimelineApi = {
      messages: async () => ({ messages: [], hasMore: false, headSeq: 0 }),
      threadMessages: async () => [],
      upload: async () => {
        throw new Error('No uploads in this test.');
      },
      send: async () => [],
      newId: () => 'req-1',
    };
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(systemNotice(1, noticeBody));
    timeline.apply({
      ...systemNotice(2, '!agent-change stay-on-track confirm'),
      sender: { clientId: 'u', name: 'Alex', kind: 'human', agentId: null, userId: 'u1' },
    });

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

    expect(screen.getByTestId('agent-confirm-notice')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Confirm' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Drop' })).not.toBeInTheDocument();
  });

  it('hides Confirm and Drop buttons once the 2-minute confirmation window has lapsed', () => {
    const api: TimelineApi = {
      messages: async () => ({ messages: [], hasMore: false, headSeq: 0 }),
      threadMessages: async () => [],
      upload: async () => {
        throw new Error('No uploads in this test.');
      },
      send: async () => [],
      newId: () => 'req-1',
    };
    const timeline = new ChatTimeline('room-1', api);
    const expiredAt = new Date(Date.now() - 5 * 60_000).toISOString();
    timeline.apply(systemNotice(1, noticeBody, expiredAt));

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

    expect(screen.getByTestId('agent-confirm-notice')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Confirm' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Drop' })).not.toBeInTheDocument();
  });
});
