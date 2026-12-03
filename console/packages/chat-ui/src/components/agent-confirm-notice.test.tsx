// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '../contracts/chats';
import { ChatHostProvider } from '../host';
import { ChatTimeline, type TimelineApi } from '../stores/chat-timeline-store';
import { stubChatHost } from '../testing';
import { AGENT_CHANGE_ANSWER_MS } from './agent-change-buttons';
import { NO_ENTRANCE } from './chat-entrance';
import { ChatTimelineView } from './chat-timeline';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function makeApi(sent: { body: string; threadRootId: string | null }[] = []): TimelineApi {
  return {
    messages: async () => ({ messages: [], hasMore: false, headSeq: 0 }),
    threadMessages: async () => [],
    upload: async () => {
      throw new Error('No uploads in this test.');
    },
    send: async (_roomId, request) => {
      sent.push({ body: request.body, threadRootId: request.threadRootId });
      return [];
    },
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
    agentChange: null,
    agentChangeSettled: null,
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

describe('ChatTimelineView agent change buttons', () => {
  const body =
    'Only the owner can make it so, by sending `!agent-change builder confirm`.\n\nOr drop it.';
  const notice = (sentAt = new Date().toISOString()): ChatMessage => ({
    ...systemNotice(1, body, sentAt),
    agentChange: { agentName: 'builder', nonce: 'n-1' },
  });

  function view(timeline: ChatTimeline) {
    return render(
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
  }

  it('sends the command for this request, threaded under the notice, and waits', async () => {
    const sent: { body: string; threadRootId: string | null }[] = [];
    const timeline = new ChatTimeline('room-1', makeApi(sent));
    timeline.apply(notice());
    view(timeline);

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await act(async () => {});

    expect(sent).toEqual([{ body: '!agent-change builder confirm n-1', threadRootId: 'm1' }]);
    expect(screen.getByRole('button', { name: 'Approve' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Drop' })).toBeDisabled();
  });

  it('gives the buttons back when Switch answers without deciding it', async () => {
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(notice());
    view(timeline);
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await act(async () => {});
    expect(screen.getByRole('button', { name: 'Approve' })).toBeDisabled();

    act(() =>
      timeline.apply({
        ...systemNotice(2, "⚠️ Only the agent's owner can confirm a change. Nothing was changed."),
        threadRootId: 'm1',
      })
    );

    expect(screen.getByRole('button', { name: 'Approve' })).toBeEnabled();
  });

  it('gives the buttons back when no answer comes', () => {
    vi.useFakeTimers();
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(notice());
    view(timeline);
    fireEvent.click(screen.getByRole('button', { name: 'Drop' }));
    expect(screen.getByRole('button', { name: 'Drop' })).toBeDisabled();

    act(() => vi.advanceTimersByTime(AGENT_CHANGE_ANSWER_MS));

    expect(screen.getByRole('button', { name: 'Drop' })).toBeEnabled();
  });

  it('drops with the Drop button', async () => {
    const sent: { body: string; threadRootId: string | null }[] = [];
    const timeline = new ChatTimeline('room-1', makeApi(sent));
    timeline.apply(notice());
    view(timeline);

    fireEvent.click(screen.getByRole('button', { name: 'Drop' }));
    await act(async () => {});

    expect(sent).toEqual([{ body: '!agent-change builder drop n-1', threadRootId: 'm1' }]);
  });

  it('shows how it ended in place of the buttons once Switch answers', () => {
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(notice());
    view(timeline);
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();

    act(() =>
      timeline.apply({
        ...systemNotice(2, 'Changed `builder`, as helper asked'),
        threadRootId: 'm1',
        agentChangeSettled: { noticeId: 'm1', text: '✅ Approved by ada' },
      })
    );

    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
    expect(screen.getByTestId('agent-change-settled')).toHaveTextContent('✅ Approved by ada');
  });

  it('hides the buttons once the request lapses', () => {
    vi.useFakeTimers();
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(notice(new Date(Date.now() - 100_000).toISOString()));
    view(timeline);
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(20_001));

    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
  });

  it('draws no buttons for a notice that already lapsed', () => {
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(notice(new Date(Date.now() - 121_000).toISOString()));
    view(timeline);

    expect(screen.getByTestId('structured-system-notice')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
  });
});
