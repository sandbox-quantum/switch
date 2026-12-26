// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import type { ChatMessage } from '@switch-console/switch-client/contracts/chats';
import {
  ChatTimeline,
  type TimelineApi,
} from '@switch-console/switch-client/stores/chat-timeline-store';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ChatHostProvider } from '../host';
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
    press: async () => [],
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
    secretRequest: null,
    ui: null,
    uiAnswer: null,
    uiPress: null,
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
          direct={false}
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
          direct={false}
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
    'planner wants to change builder\n\nRaul can reply `!agent-change builder confirm` or `… drop` within 10 minutes.';
  const cardText = 'planner wants to change builder\n\nOnly Raul can approve';
  const inMinutes = (minutes: number) => Math.floor(Date.now() / 1000) + minutes * 60;
  const notice = (expiresAt = inMinutes(10), ownerId = 'me'): ChatMessage => ({
    ...systemNotice(1, body),
    agentChange: {
      agentName: 'builder',
      nonce: 'n-1',
      text: cardText,
      ownerName: 'Raul',
      ownerId,
      expiresAt,
    },
  });
  const answer = (
    seq: number,
    state: string,
    text: string,
    expiresAt: number | null = null
  ): ChatMessage => ({
    ...systemNotice(seq, `answer ${seq}`),
    threadRootId: 'm1',
    agentChangeSettled: { noticeId: 'm1', state, text, expiresAt },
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
          direct={false}
        />
      </ChatHostProvider>
    );
  }

  it('shows the card text, not the command, with when it expires', () => {
    const timeline = new ChatTimeline('room-1', makeApi());
    const expiresAt = inMinutes(10);
    timeline.apply(notice(expiresAt));
    view(timeline);

    const card = screen.getByTestId('structured-system-notice');
    expect(card).toHaveTextContent('Only Raul can approve');
    expect(card.textContent).not.toContain('!agent-change');
    const time = new Date(expiresAt * 1000).toLocaleTimeString([], {
      hour: '2-digit',
      minute: '2-digit',
    });
    expect(screen.getByTestId('agent-change-expiry')).toHaveTextContent(`expires at ${time}`);
  });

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

  it('draws the buttons as not pressable for anyone but the owner, and says who can', async () => {
    const sent: { body: string; threadRootId: string | null }[] = [];
    const timeline = new ChatTimeline('room-1', makeApi(sent));
    timeline.apply(notice(inMinutes(10), 'raul'));
    view(timeline);

    expect(screen.getByRole('button', { name: 'Approve' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Drop' })).toBeDisabled();
    expect(screen.getByTestId('structured-system-notice')).toHaveTextContent(
      'Only Raul can answer this'
    );
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await act(async () => {});
    expect(sent).toEqual([]);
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

  it('sends the command into the thread of a notice posted inside one', async () => {
    const sent: { body: string; threadRootId: string | null }[] = [];
    const timeline = new ChatTimeline('room-1', makeApi(sent));
    timeline.apply({ ...notice(), threadRootId: 'root-1' });
    view(timeline);

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await act(async () => {});

    expect(sent).toEqual([{ body: '!agent-change builder confirm n-1', threadRootId: 'root-1' }]);
    expect(screen.getByRole('button', { name: 'Approve' })).toBeDisabled();
  });

  it("gives a threaded notice's buttons back when Switch answers in its thread", async () => {
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply({ ...notice(), threadRootId: 'root-1' });
    view(timeline);
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await act(async () => {});
    expect(screen.getByRole('button', { name: 'Approve' })).toBeDisabled();

    act(() =>
      timeline.apply({
        ...systemNotice(2, "⚠️ Only the agent's owner can confirm a change. Nothing was changed."),
        threadRootId: 'root-1',
      })
    );

    expect(screen.getByRole('button', { name: 'Approve' })).toBeEnabled();
  });

  it('shows how a threaded notice ended once Switch answers in its thread', () => {
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply({ ...notice(), threadRootId: 'root-1' });
    view(timeline);

    act(() =>
      timeline.apply({
        ...answer(2, 'approved', 'planner wants to change builder\n\n✅ Approved by Raul'),
        threadRootId: 'root-1',
      })
    );

    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
    expect(screen.getByTestId('structured-system-notice')).toHaveTextContent('✅ Approved by Raul');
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

  it('shows how it ended in place of the notice and its buttons once Switch answers', () => {
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(notice());
    view(timeline);
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();

    act(() =>
      timeline.apply(
        answer(2, 'approved', 'planner wants to change builder\n\n✅ Approved by Raul')
      )
    );

    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
    const card = screen.getByTestId('structured-system-notice');
    expect(card).toHaveTextContent('✅ Approved by Raul');
    expect(card).not.toHaveTextContent('Only Raul can approve');
  });

  it('hides Approve and Drop once the request expires', () => {
    vi.useFakeTimers();
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(notice(Math.floor(Date.now() / 1000) + 20));
    view(timeline);
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(20_001));

    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Ask again' })).not.toBeInTheDocument();
  });

  it('draws no Approve or Drop for a notice that already expired', () => {
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(notice(inMinutes(-1)));
    view(timeline);

    expect(screen.getByTestId('structured-system-notice')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
  });

  it('offers Ask again once Switch says it expired, and sends it for this request', async () => {
    const sent: { body: string; threadRootId: string | null }[] = [];
    const timeline = new ChatTimeline('room-1', makeApi(sent));
    timeline.apply(notice(inMinutes(-1)));
    timeline.apply(answer(2, 'expired', 'planner wanted to change builder\n\n⌛ Expired'));
    view(timeline);

    expect(screen.getByTestId('structured-system-notice')).toHaveTextContent('⌛ Expired');
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));
    await act(async () => {});

    expect(sent).toEqual([{ body: '!agent-change builder again n-1', threadRootId: 'm1' }]);
    expect(screen.getByRole('button', { name: 'Ask again' })).toBeDisabled();
  });

  it('puts Approve and Drop back, ready, once the request is reopened', async () => {
    const sent: { body: string; threadRootId: string | null }[] = [];
    const timeline = new ChatTimeline('room-1', makeApi(sent));
    timeline.apply(notice(inMinutes(-1)));
    timeline.apply(answer(2, 'expired', '⌛ Expired'));
    view(timeline);
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));
    await act(async () => {});

    act(() => timeline.apply(answer(3, 'waiting', cardText, inMinutes(10))));

    expect(screen.queryByRole('button', { name: 'Ask again' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Approve' })).toBeEnabled();
    expect(screen.getByTestId('structured-system-notice')).toHaveTextContent(
      'Only Raul can approve'
    );
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await act(async () => {});
    expect(sent.at(-1)).toEqual({ body: '!agent-change builder confirm n-1', threadRootId: 'm1' });
  });

  it('draws no buttons once a reopened request expires again', () => {
    vi.useFakeTimers();
    const timeline = new ChatTimeline('room-1', makeApi());
    timeline.apply(notice(inMinutes(-1)));
    timeline.apply(answer(2, 'expired', '⌛ Expired'));
    timeline.apply(answer(3, 'waiting', cardText, Math.floor(Date.now() / 1000) + 30));
    view(timeline);
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(30_001));

    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
  });
});
