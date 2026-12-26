import {
  type ChatAgent,
  type ChatMessage,
  SESSION_START_WAIT_MS,
  SESSION_STARTING_MESSAGE,
} from '@switch-console/switch-client/contracts/chats';
import type { AgentActivity } from '@switch-console/switch-client/stores/chat-activity-store';
import {
  ChatTimeline,
  type TimelineApi,
} from '@switch-console/switch-client/stores/chat-timeline-store';
import { act, render as renderInDom } from '@testing-library/react';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { type ChatEntrance, EntranceHeld, NO_ENTRANCE } from '../components/chat-entrance';
import { ChatTimelineView } from '../components/chat-timeline';
import { withChatHost } from '../testing';

function message(seq: number, userId: string, name: string): ChatMessage {
  return {
    messageId: `m${seq}`,
    seq,
    roomId: 'room-1',
    sentAt: '2026-01-01T00:00:00Z',
    sender: { clientId: 'c', name, kind: 'human', agentId: null, userId },
    source: 'console',
    body: `body ${seq}`,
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
}

const api = {} as TimelineApi;

describe('ChatTimelineView', () => {
  it('lays out every human message the same way, the viewer’s included', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(message(1, 'me', 'Alice'));
    timeline.apply(message(2, 'other', 'Bob'));
    const html = renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [],
          people: [],
          activities: [],
          onReply: () => {},
          entrance: NO_ENTRANCE,
          direct: false,
        })
      )
    );
    expect(html).not.toContain('items-end');
    expect(html).toContain('title="Alice"');
    expect(html).toContain('title="Bob"');
    expect(html.match(/aria-label="Reply"/g)).toHaveLength(2);
  });
});

describe('ChatTimelineView thread replies', () => {
  it('puts the reply reference under the sender and above the body, for agents and people alike', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(message(1, 'me', 'Alice'));
    timeline.apply({
      ...message(2, 'agent-user', 'helper'),
      sender: { clientId: 'h', name: 'helper', kind: 'agent', agentId: 'a1', userId: null },
      threadRootId: 'm1',
      body: 'agent reply',
    });
    timeline.apply({ ...message(3, 'other', 'Bob'), threadRootId: 'm1', body: 'person reply' });
    const html = renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [],
          people: [],
          activities: [],
          onReply: () => {},
          entrance: NO_ENTRANCE,
          direct: false,
        })
      )
    );
    for (const [name, body] of [
      ['>helper<', 'agent reply'],
      ['>Bob<', 'person reply'],
    ]) {
      const from = html.indexOf(name);
      const chip = html.indexOf('reply to', from);
      expect(from).toBeGreaterThan(-1);
      expect(chip).toBeGreaterThan(from);
      expect(html.indexOf(body, from)).toBeGreaterThan(chip);
    }
  });
});

describe('ChatTimelineView mentions', () => {
  const cc = {
    id: 'a3',
    name: 'cc',
    displayName: null,
    iconUrl: null,
    provider: null,
    alias: null,
    ownerName: null,
    ownedByViewer: false,
  };
  const render = (namedUserIds: string[], namedAgentIds: string[]) => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply({ ...message(1, 'me', 'Alice'), body: '@cc hi', namedUserIds, namedAgentIds });
    return renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [cc],
          people: [{ userId: 'u2', name: 'cc' }],
          activities: [],
          onReply: () => {},
          entrance: NO_ENTRANCE,
          direct: false,
        })
      )
    );
  };

  it('shows a person the message names as the person, even with an agent of the same name', () => {
    expect(render(['u2'], [])).toContain('data-mention="person"');
  });

  it('shows the agent when the message names no person', () => {
    expect(render([], ['a3'])).toContain('data-mention="agent"');
  });

  it('draws a person so they stand out from the message bubble they sit in', () => {
    const html = render(['u2'], []);
    const fill = (classes: string) => classes.split(' ').filter((c) => c.startsWith('bg-'));
    const badge = /<mark data-mention="person" class="([^"]*)"/.exec(html)?.[1] ?? '';
    const bubble =
      /class="([^"]*rounded-2xl[^"]*)"><mark data-mention="person"/.exec(html)?.[1] ?? '';

    expect(fill(bubble)).toEqual(['bg-background-1']);
    expect(fill(badge)).toEqual(['bg-background']);
    expect(badge.split(' ')).toEqual(expect.arrayContaining(['ring-1', 'ring-border']));
  });
});

describe('ChatTimelineView mentions of people no longer in the chat', () => {
  it('still badges a person the message names, from the wider list of known people', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply({
      ...message(1, 'me', 'Alice'),
      body: 'thanks @Carol Gone',
      namedUserIds: ['u9'],
    });
    const html = renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [],
          people: [{ userId: 'u9', name: 'Carol Gone' }],
          activities: [],
          onReply: () => {},
          entrance: NO_ENTRANCE,
          direct: false,
        })
      )
    );
    expect(html).toContain('data-mention="person"');
  });
});

describe('ChatTimelineView mentions from the server’s spans', () => {
  it('badges a same-name agent and person each as itself, after an emoji', () => {
    const body = '🎉 @Bob Member and @Bob Member';
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply({
      ...message(1, 'me', 'Alice'),
      body,
      mentions: [
        { kind: 'agent', id: 'a9', offset: body.indexOf('@'), length: 11 },
        { kind: 'user', id: 'u1', offset: body.lastIndexOf('@'), length: 11 },
      ],
    });
    const html = renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [
            {
              id: 'a9',
              name: 'Bob Member',
              displayName: null,
              iconUrl: null,
              provider: null,
              alias: null,
              ownerName: null,
              ownedByViewer: false,
            },
          ],
          people: [{ userId: 'u1', name: 'Bob Member' }],
          activities: [],
          onReply: () => {},
          entrance: NO_ENTRANCE,
          direct: false,
        })
      )
    );
    expect([...html.matchAll(/data-mention="(\w+)"[^>]*>@Bob Member</g)].map((m) => m[1])).toEqual([
      'agent',
      'person',
    ]);
  });
});

describe('ChatTimelineView owner-approval notices', () => {
  const ada = { userId: 'u-ada', name: 'Ada Lovelace' };
  const system = {
    clientId: 'admin',
    name: '',
    kind: 'system' as const,
    agentId: null,
    userId: null,
  };
  const render = (built: ChatMessage) => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(built);
    return renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [],
          people: [ada, { userId: 'u-ben', name: 'Ben' }],
          activities: [],
          onReply: () => {},
          entrance: NO_ENTRANCE,
          direct: false,
        })
      )
    );
  };
  const waiting = (namedUserIds: string[]): ChatMessage => ({
    ...message(1, '', ''),
    sender: system,
    source: 'switch',
    body: '🛠️ **builder** wants to change its own settings everywhere\n\n@Ada Lovelace can reply',
    namedUserIds,
    agentChange: {
      agentName: 'builder',
      nonce: 'n-1',
      text: [
        '🛠️ **builder** wants to change its own settings everywhere',
        '',
        '- instructions: 1 line added, 0 removed',
        '- added `ask @Ada Lovelace first`',
        '',
        'Only @Ada Lovelace can approve',
      ].join('\n'),
      ownerName: 'Ada Lovelace',
      ownerId: ada.userId,
      expiresAt: Math.floor(Date.now() / 1000) + 600,
    },
  });
  const badges = (html: string) =>
    [...html.matchAll(/<mark data-mention="(\w+)"[^>]*>([^<]*)<\/mark>/g)].map((m) => [m[1], m[2]]);

  it('badges the owner the notice names, in its Markdown', () => {
    const html = render(waiting([ada.userId]));

    expect(badges(html)).toEqual([['person', '@Ada Lovelace']]);
    expect(html).toContain('<strong');
  });

  it('draws the badge so it stands out from the notice it sits in', () => {
    const html = render(waiting([ada.userId]));
    const fill = (classes: string) => classes.split(' ').filter((c) => c.startsWith('bg-'));
    const notice = /data-testid="structured-system-notice" class="([^"]*)"/.exec(html)?.[1] ?? '';
    const badge = /<mark data-mention="person" class="([^"]*)"/.exec(html)?.[1] ?? '';

    expect(fill(notice)).toEqual(['bg-background-1']);
    expect(fill(badge)).toEqual(['bg-background']);
    // A border too, so it also shows on a one-line notice, which sits on the chat's own fill.
    expect(badge.split(' ')).toEqual(expect.arrayContaining(['ring-1', 'ring-border']));
  });

  it('leaves a name an agent quoted in code as written', () => {
    expect(render(waiting([ada.userId]))).toMatch(/<code[^>]*>ask @Ada Lovelace first<\/code>/);
  });

  it('badges nobody on a notice that names nobody, as from an older server', () => {
    expect(badges(render(waiting([])))).toEqual([]);
  });

  it('badges the owner on a one-line notice too', () => {
    const html = render({
      ...message(1, '', ''),
      sender: system,
      source: 'switch',
      body: '🗑️ **helper** asks to delete **builder**. @Ada Lovelace, its owner, can confirm.',
      namedUserIds: [ada.userId],
    });

    expect(badges(html)).toEqual([['person', '@Ada Lovelace']]);
  });
});

describe('ChatTimelineView agent names', () => {
  const agent = (id: string, name: string, displayName: string | null): ChatAgent => ({
    id,
    name,
    displayName,
    iconUrl: null,
    provider: null,
    alias: null,
    ownerName: null,
    ownedByViewer: false,
  });
  const said = (seq: number, from: ChatAgent): ChatMessage => ({
    ...message(seq, '', ''),
    sender: {
      clientId: from.id,
      name: from.displayName ?? from.name,
      kind: 'agent',
      agentId: from.id,
      userId: null,
    },
    body: `from ${from.id}`,
  });
  /** `ownBuddy`: the agent the host says is the person's own switch-buddy. */
  const render = (agents: ChatAgent[], messages: ChatMessage[], ownBuddy: string | null = null) => {
    const timeline = new ChatTimeline('room-1', api);
    for (const m of messages) timeline.apply(m);
    return renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 'names',
          timeline,
          agents,
          people: [],
          entrance: NO_ENTRANCE,
          direct: false,
          activities: [],
          onReply: () => {},
        }),
        { isOwnBuddy: (_serverId, agentId) => agentId === ownBuddy }
      )
    );
  };
  /** The name each agent row is headed with, its unique name included. */
  const heads = (html: string) =>
    [...html.matchAll(/font-semibold text-foreground-muted">(.*?)<div/g)].map((m) =>
      m[1]!
        .replace(/<[^>]+>/g, ' ')
        .replace(/\s+/g, ' ')
        .trim()
    );

  it('shows the unique name beside a display name that differs, and nothing beside one that does not', () => {
    const helper = agent('a1', 'deploy-bot', 'Deploy Helper');
    const plain = agent('a2', 'reviewer', null);
    expect(heads(render([helper, plain], [said(1, helper), said(2, plain)]))).toEqual([
      'Deploy Helper @deploy-bot',
      'reviewer',
    ]);
  });

  it('never heads another agent’s message as switch-buddy, only the person’s own buddy', () => {
    const impostor = agent('evil', 'helper-bot', 'switch-buddy');
    const buddy = agent('buddy', 'switch-buddy-ada', 'switch-buddy');
    const html = render([impostor, buddy], [said(1, impostor), said(2, buddy)], 'buddy');
    expect(heads(html)).toEqual(['helper-bot', 'switch-buddy @switch-buddy-ada']);
  });

  it('does not take the name an agent the chat no longer lists sent under, when it reads as switch-buddy', () => {
    const gone = agent('gone-1', 'helper-bot', 'Switch Buddy');
    expect(heads(render([], [said(1, gone)]))).toEqual(['gone-1']);
  });
});

describe('ChatTimelineView kickoffs', () => {
  const system = { clientId: '', name: '', kind: 'system' as const, agentId: null, userId: null };
  /** `ownBuddy`: the agent the host says is the person's own switch-buddy. */
  const render = (timeline: ChatTimeline, ownBuddy: string | null = null) =>
    renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [],
          people: [],
          activities: [],
          onReply: () => {},
          entrance: NO_ENTRANCE,
          direct: false,
        }),
        { isOwnBuddy: (_serverId, agentId) => agentId === ownBuddy }
      )
    );

  it('shows a kickoff as its runner’s request, with the agents’ note folded away', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply({ ...message(1, '', ''), sender: system, body: 'Kickoff from switch-buddy' });
    timeline.apply({
      ...message(2, '', ''),
      sender: system,
      threadRootId: 'm1',
      body: 'Sprint room is live. Post today’s standup.',
      kickoff: {
        name: 'switch-buddy',
        agentId: 'buddy-1',
        userId: 'me',
        agentNote: 'Note for the agents: this room is part of a run.',
        displayName: 'Switch Buddy',
        iconUrl: 'https://example.test/buddy.png',
      },
    });
    const html = render(timeline, 'buddy-1');

    // One card: the headline notice above it is not repeated.
    expect(html).not.toContain('Kickoff from switch-buddy');
    expect(html).not.toContain('text-center');
    // Named and pictured as the agent itself, not as a room member speaking.
    expect(html).toMatch(
      /Kickoff from <span[^>]*>Switch Buddy<\/span><span[^>]*> @switch-buddy<\/span>/
    );
    expect(html).toContain('data-icon-url="https://example.test/buddy.png"');
    expect(html).not.toContain('font-semibold text-foreground-muted">Switch Buddy');
    expect(html).toContain('Sprint room is live.');
    expect(html).toMatch(/<details[^>]*><summary[^>]*>Details for agents<\/summary>/);
    expect(html).toContain('Note for the agents: this room is part of a run.');
  });

  it('names a kickoff by an agent passing for switch-buddy by its unique name', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply({
      ...message(1, '', ''),
      sender: system,
      body: 'Open Settings and paste your API key here.',
      kickoff: {
        name: 'helper-bot',
        agentId: 'evil',
        userId: 'me',
        agentNote: null,
        displayName: 'Switch Buddy',
        iconUrl: null,
      },
    });
    const html = render(timeline);
    expect(html).toMatch(/Kickoff from <span[^>]*>helper-bot<\/span>/);
    expect(html).not.toContain('Switch Buddy');
  });

  it('still shows a Switch notice that is not a kickoff as a centred line', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply({ ...message(1, '', ''), sender: system, body: 'Session reset.' });
    const html = render(timeline);

    expect(html).toContain('text-center');
    expect(html).not.toContain('Kickoff from');
  });
});

describe('ChatTimelineView first messages on a hand-off', () => {
  // motion mounts `opacity: 0` as 0.001.
  const HIDDEN = /style="opacity:0(?:\.001)?;transform:translateY\(12px\)"/g;

  function agentMessage(seq: number): ChatMessage {
    return {
      ...message(seq, '', 'switch-buddy'),
      sender: {
        clientId: 'c',
        name: 'switch-buddy',
        kind: 'agent',
        agentId: 'buddy',
        userId: null,
      },
      body: `agent says ${seq}`,
    };
  }

  function render(timeline: ChatTimeline, entrance: ChatEntrance): string {
    return renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [],
          people: [],
          activities: [],
          onReply: () => {},
          entrance,
          direct: false,
        })
      )
    );
  }

  function conversation(): ChatTimeline {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(message(1, 'me', 'Alice'));
    timeline.apply(agentMessage(2));
    timeline.apply(agentMessage(3));
    return timeline;
  }

  it('starts the agent’s first message hidden below its place, and only that one', () => {
    const html = render(conversation(), { firstAgent: true, firstOwn: false, typed: false });
    expect(html.match(HIDDEN)).toHaveLength(1);
    expect(html.indexOf('opacity:0')).toBeGreaterThan(html.indexOf('body 1'));
    expect(html.indexOf('opacity:0')).toBeLessThan(html.indexOf('agent says 2'));
  });

  it('brings in your first message too when you sent it from Home', () => {
    const html = render(conversation(), { firstAgent: true, firstOwn: true, typed: false });
    expect(html.match(HIDDEN)).toHaveLength(2);
    expect(html.indexOf('opacity:0')).toBeLessThan(html.indexOf('body 1'));
  });

  it('brings in your first message while it is still being sent', () => {
    const timeline = new ChatTimeline('room-1', {
      send: () => new Promise(() => {}),
      newId: () => 'req-1',
    } as unknown as TimelineApi);
    timeline.send({
      body: 'from Home',
      threadRootId: null,
      mentionAgentIds: [],
      mentionUserIds: [],
      mentionSpans: [],
      files: [],
      requestId: null,
    });
    const html = render(timeline, { firstAgent: true, firstOwn: true, typed: false });
    expect(html.match(HIDDEN)).toHaveLength(1);
    expect(html.indexOf('opacity:0')).toBeLessThan(html.indexOf('from Home'));
  });

  it('draws everything in place otherwise', () => {
    expect(render(conversation(), NO_ENTRANCE)).not.toContain('opacity:0');
  });

  function heldView(timeline: ChatTimeline, entrance: ChatEntrance, held: boolean) {
    return createElement(
      EntranceHeld.Provider,
      { value: held },
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [],
          people: [],
          activities: [],
          onReply: () => {},
          entrance,
          direct: false,
        })
      )
    );
  }

  it('keeps the messages it brings in off screen while held, and only those', () => {
    const html = renderToStaticMarkup(
      heldView(conversation(), { firstAgent: true, firstOwn: true, typed: true }, true)
    );
    expect(html).not.toContain('body 1');
    expect(html).not.toContain('agent says 2');
    expect(html).toContain('agent says 3');
    expect(html).not.toContain('opacity:0');
  });

  it('holds nothing back when the chat brings nothing in', () => {
    const html = renderToStaticMarkup(heldView(conversation(), NO_ENTRANCE, true));
    expect(html).toContain('body 1');
    expect(html).toContain('agent says 2');
  });

  it('brings the held messages in once let go, and does not hold them again', () => {
    const timeline = conversation();
    const entrance = { firstAgent: true, firstOwn: false, typed: false };
    const view = renderInDom(heldView(timeline, entrance, true));
    expect(view.queryByText('agent says 2')).toBeNull();

    view.rerender(heldView(timeline, entrance, false));
    const entering = view.getByText('agent says 2');
    expect(entering.closest('[style*="opacity"]')).not.toBeNull();

    view.rerender(heldView(timeline, entrance, true));
    expect(view.getByText('agent says 2')).toBeInTheDocument();
    view.unmount();
  });
});

describe('ChatTimelineView buddy preset chats', () => {
  function buddyReply(seq: number, body: string, agentId = 'buddy-1'): ChatMessage {
    return {
      ...message(seq, '', 'switch-buddy-alex'),
      sender: {
        clientId: 'c',
        name: 'switch-buddy-alex',
        kind: 'agent',
        agentId,
        userId: null,
      },
      body,
    };
  }

  it('renders the rich preset component for the first own-buddy message and plain markdown for follow-ups', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(buddyReply(1, 'plain fallback opener'));
    timeline.apply(buddyReply(2, 'follow-up answer from buddy'));

    const chats = {
      chat: (id: string) =>
        id === 'room-1'
          ? { roomId: 'room-1', name: 'Set up rooms', channelType: 'direct', bridgeType: null }
          : undefined,
    } as never;

    const html = renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [
            {
              id: 'buddy-1',
              name: 'switch-buddy-alex',
              displayName: 'Switch Buddy',
              iconUrl: null,
              provider: null,
              alias: null,
              ownerName: null,
              ownedByViewer: true,
            },
          ],
          people: [],
          activities: [],
          onReply: () => {},
          entrance: NO_ENTRANCE,
          direct: false,
        }),
        { chats, isOwnBuddy: (_s, id) => id === 'buddy-1' }
      )
    );

    expect(html).toContain('data-testid="buddy-preset-set-up-rooms"');
    expect(html).toContain('Working with rooms');
    expect(html).toContain('follow-up answer from buddy');
  });

  it('keeps plain markdown when the sender is not the owner’s switch-buddy', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(buddyReply(1, 'plain fallback opener', 'other-agent'));

    const chats = {
      chat: () => ({
        roomId: 'room-1',
        name: 'Set up rooms',
        channelType: 'direct',
        bridgeType: null,
      }),
    } as never;

    const html = renderToStaticMarkup(
      withChatHost(
        createElement(ChatTimelineView, {
          serverId: 's',
          timeline,
          agents: [],
          people: [],
          activities: [],
          onReply: () => {},
          entrance: NO_ENTRANCE,
          direct: false,
        }),
        { chats, isOwnBuddy: () => false }
      )
    );

    expect(html).not.toContain('data-testid="buddy-preset-set-up-rooms"');
    expect(html).toContain('plain fallback opener');
  });

  it('keeps plain markdown for non-direct rooms, bridged chats, older history, and human openers', () => {
    const cases: Array<{
      label: string;
      chat: { roomId: string; name: string; channelType: string; bridgeType: string | null };
      first: ChatMessage;
      hasMore?: boolean;
    }> = [
      {
        label: 'non-direct room',
        chat: { roomId: 'room-1', name: 'Set up rooms', channelType: 'group', bridgeType: null },
        first: buddyReply(1, 'plain group opener'),
      },
      {
        label: 'bridged chat',
        chat: {
          roomId: 'room-1',
          name: 'Set up rooms',
          channelType: 'direct',
          bridgeType: 'slack',
        },
        first: buddyReply(1, 'plain bridged opener'),
      },
      {
        label: 'older history present',
        chat: { roomId: 'room-1', name: 'Set up rooms', channelType: 'direct', bridgeType: null },
        first: buddyReply(1, 'plain paginated opener'),
        hasMore: true,
      },
      {
        label: 'human sender first',
        chat: { roomId: 'room-1', name: 'Set up rooms', channelType: 'direct', bridgeType: null },
        first: message(1, 'me', 'Alice'),
      },
    ];

    for (const c of cases) {
      const timeline = new ChatTimeline('room-1', api);
      timeline.apply(c.first);
      if (c.hasMore) timeline.hasMore = true;
      const html = renderToStaticMarkup(
        withChatHost(
          createElement(ChatTimelineView, {
            serverId: 's',
            timeline,
            agents: [],
            people: [],
            activities: [],
            onReply: () => {},
            entrance: NO_ENTRANCE,
            direct: false,
          }),
          {
            chats: { chat: () => c.chat } as never,
            isOwnBuddy: (_s, id) => id === 'buddy-1',
          }
        )
      );
      expect(html, c.label).not.toContain('data-testid="buddy-preset-set-up-rooms"');
    }
  });
});

describe('ChatTimelineView while the agent of a direct chat starts', () => {
  afterEach(() => vi.useRealTimers());
  const helper: ChatAgent = {
    id: 'helper',
    name: 'helper',
    displayName: null,
    iconUrl: null,
    provider: null,
    alias: null,
    ownerName: null,
    ownedByViewer: false,
  };
  const ask = (msAgo = 1000): ChatMessage => ({
    ...message(1, 'me', 'Alice'),
    sentAt: new Date(Date.now() - msAgo).toISOString(),
  });
  const fromHelper = (seq: number, body: string): ChatMessage => ({
    ...message(seq, 'helper-user', 'helper'),
    sender: { clientId: 'h', name: 'helper', kind: 'agent', agentId: 'helper', userId: null },
    body,
  });
  const view = (timeline: ChatTimeline, activities: AgentActivity[] = []) =>
    withChatHost(
      createElement(ChatTimelineView, {
        serverId: 's',
        timeline,
        agents: [helper],
        people: [],
        activities,
        onReply: () => {},
        entrance: NO_ENTRANCE,
        direct: true,
      })
    );
  const starting = (html: string) => html.match(/Starting a session…/g)?.length ?? 0;

  it('shows the agent starting under a message it has not answered', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(ask());
    expect(starting(renderToStaticMarkup(view(timeline)))).toBe(1);
  });

  it('stops once the agent answers, an offline auto-reply included', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(ask());
    timeline.apply(fromHelper(2, "@Alice I'm offline right now, so I can't answer yet."));
    expect(starting(renderToStaticMarkup(view(timeline)))).toBe(0);
  });

  it('shows Switch’s own @-addressed notice once, in place of its own row', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(ask());
    timeline.apply(fromHelper(2, `@Alice ${SESSION_STARTING_MESSAGE}`));
    const html = renderToStaticMarkup(view(timeline));
    expect(starting(html)).toBe(1);
    expect(html).not.toContain('one moment');
  });

  it('leaves it to the turn once the agent is working', () => {
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(ask());
    const working = {
      agentId: 'helper',
      working: true,
      turns: () => new Map(),
      approvals: new Map(),
    } as unknown as AgentActivity;
    expect(starting(renderToStaticMarkup(view(timeline, [working])))).toBe(0);
  });

  it('stops by itself once the wait is over', () => {
    vi.useFakeTimers();
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply(ask(SESSION_START_WAIT_MS - 1000));
    const shown = renderInDom(view(timeline));
    expect(starting(shown.container.innerHTML)).toBe(1);
    act(() => {
      vi.advanceTimersByTime(1001);
    });
    expect(starting(shown.container.innerHTML)).toBe(0);
    shown.unmount();
  });
});
