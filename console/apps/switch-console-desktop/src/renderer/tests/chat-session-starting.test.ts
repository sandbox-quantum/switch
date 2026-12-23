import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import {
  awaitingAgentStart,
  type ChatMessage,
  isSessionStartingNotice,
  liveSessionStartingNotices,
  SESSION_START_WAIT_MS,
  SESSION_STARTING_MESSAGE,
  TURN_FAILED_PHRASE,
  USAGE_LIMIT_STOP_PHRASE,
  turnEndNotice,
  UNPOSTED_REPLY_MESSAGE,
} from '@switch-console/switch-client/contracts/chats';
import { describe, expect, it } from 'vitest';

function message(messageId: string, clientId: string, body: string): ChatMessage {
  return {
    messageId,
    body,
    sender: { clientId, name: clientId, kind: 'agent', agentId: clientId, userId: null },
  } as unknown as ChatMessage;
}

function ask(messageId: string): ChatMessage {
  return {
    messageId,
    body: 'please help',
    sender: { clientId: 'me', name: 'me', kind: 'human', agentId: null, userId: 'me' },
  } as unknown as ChatMessage;
}

const noTurns = new Map<string, Set<string>>();

describe('session-starting notices', () => {
  it('shows a notice while it is the latest message from its agent', () => {
    const messages = [
      message('$ask', 'helper', 'hi'),
      message('$start', 'helper', SESSION_STARTING_MESSAGE),
      message('$other', 'reviewer', 'unrelated'),
    ];
    expect(liveSessionStartingNotices(messages, noTurns)).toEqual(new Set(['$start']));
  });

  it('hides a notice once its agent posts again', () => {
    const messages = [
      message('$start', 'helper', SESSION_STARTING_MESSAGE),
      message('$reply', 'helper', 'Here is the answer.'),
    ];
    expect(liveSessionStartingNotices(messages, noTurns)).toEqual(new Set());
  });

  it('hides a notice once its agent shows a turn for the message it answers', () => {
    const messages = [ask('$ask'), message('$start', 'helper', SESSION_STARTING_MESSAGE)];
    const turns = new Map([['$ask', new Set(['helper'])]]);
    expect(liveSessionStartingNotices(messages, turns)).toEqual(new Set());
  });

  it('keeps a notice while only another agent or an earlier turn shows activity', () => {
    const messages = [
      ask('$old'),
      message('$reply', 'helper', 'Done.'),
      ask('$ask'),
      message('$start', 'helper', SESSION_STARTING_MESSAGE),
    ];
    const turns = new Map([
      ['$old', new Set(['helper'])],
      ['$ask', new Set(['reviewer'])],
    ]);
    expect(liveSessionStartingNotices(messages, turns)).toEqual(new Set(['$start']));
  });

  it('recognises the notice Switch posts addressed at whoever asked', () => {
    expect(
      isSessionStartingNotice(message('$n', 'helper', `@alice ${SESSION_STARTING_MESSAGE}`))
    ).toBe(true);
    expect(
      isSessionStartingNotice(message('$n', 'helper', `@alice.b @bob ${SESSION_STARTING_MESSAGE}`))
    ).toBe(true);
    expect(
      isSessionStartingNotice(message('$n', 'helper', `@alice ${SESSION_STARTING_MESSAGE} ok`))
    ).toBe(false);
    expect(isSessionStartingNotice({ ...ask('$n'), body: SESSION_STARTING_MESSAGE })).toBe(false);
  });

  it('keeps an @-addressed notice live until its agent works on the message', () => {
    const messages = [ask('$ask'), message('$start', 'helper', `@me ${SESSION_STARTING_MESSAGE}`)];
    expect(liveSessionStartingNotices(messages, noTurns)).toEqual(new Set(['$start']));
    const turns = new Map([['$ask', new Set(['helper'])]]);
    expect(liveSessionStartingNotices(messages, turns)).toEqual(new Set());
  });

  it('matches the text the host posts', () => {
    const source = readFileSync(
      join(__dirname, '../../../../../packages/agent-providers/src/host/watcher-tools.ts'),
      'utf8'
    );
    expect(source).toContain(`SESSION_STARTING_MESSAGE = '${SESSION_STARTING_MESSAGE}'`);
  });
});

describe('awaitingAgentStart', () => {
  const now = Date.parse('2026-06-01T12:00:00Z');
  const at = (msAgo: number) => new Date(now - msAgo).toISOString();
  const sent = (messageId: string, msAgo: number, extra: Partial<ChatMessage> = {}) =>
    ({ ...ask(messageId), sentAt: at(msAgo), namedAgentIds: [], ...extra }) as ChatMessage;
  const base = {
    pending: [],
    agents: [{ id: 'helper' }],
    direct: true,
    turnAgents: noTurns,
    workingAgents: new Set<string>(),
    now,
  };
  const sending = { body: 'hello', state: 'sending', mentionAgentIds: [] };

  it('waits on the one agent of a direct chat for the latest message sent it', () => {
    expect(awaitingAgentStart({ ...base, messages: [sent('$ask', 1000)] })).toEqual({
      agentId: 'helper',
      expiresAt: now - 1000 + SESSION_START_WAIT_MS,
    });
  });

  it('waits while a send from here is still on its way', () => {
    expect(awaitingAgentStart({ ...base, messages: [], pending: [sending] })).toEqual({
      agentId: 'helper',
      expiresAt: now + SESSION_START_WAIT_MS,
    });
    expect(
      awaitingAgentStart({ ...base, messages: [], pending: [{ ...sending, state: 'failed' }] })
    ).toBeNull();
  });

  it('stops once any agent message follows, an offline auto-reply included', () => {
    const messages = [
      sent('$ask', 1000),
      message('$auto', 'helper', "@me I'm offline right now, so I can't answer yet."),
    ];
    expect(awaitingAgentStart({ ...base, messages })).toBeNull();
  });

  it('looks past system lines to the message they follow', () => {
    const system = {
      ...ask('$sys'),
      sender: { clientId: 'admin', name: '', kind: 'system', agentId: null, userId: null },
    } as unknown as ChatMessage;
    expect(awaitingAgentStart({ ...base, messages: [sent('$ask', 1000), system] })).not.toBeNull();
  });

  it('stops once the agent has a turn for the message, or is working on another', () => {
    const messages = [sent('$ask', 1000)];
    expect(
      awaitingAgentStart({
        ...base,
        messages,
        turnAgents: new Map([['$ask', new Set(['helper'])]]),
      })
    ).toBeNull();
    expect(
      awaitingAgentStart({ ...base, messages, turnAgents: new Map([['$ask', new Set(['other'])]]) })
    ).not.toBeNull();
    expect(
      awaitingAgentStart({ ...base, messages, workingAgents: new Set(['helper']) })
    ).toBeNull();
  });

  it('gives up after the wait, so a chat with no activity feed does not spin forever', () => {
    expect(
      awaitingAgentStart({ ...base, messages: [sent('$ask', SESSION_START_WAIT_MS + 1)] })
    ).toBeNull();
  });

  it('waits for nothing in a chat with no agent or several', () => {
    const messages = [sent('$ask', 1000)];
    expect(awaitingAgentStart({ ...base, messages, agents: [] })).toBeNull();
    expect(
      awaitingAgentStart({ ...base, messages, agents: [{ id: 'helper' }, { id: 'other' }] })
    ).toBeNull();
  });

  it('outside a direct chat, waits only on a message naming the agent', () => {
    const group = { ...base, direct: false };
    expect(awaitingAgentStart({ ...group, messages: [sent('$ask', 1000)] })).toBeNull();
    expect(
      awaitingAgentStart({
        ...group,
        messages: [sent('$ask', 1000, { namedAgentIds: ['helper'] })],
      })
    ).not.toBeNull();
    expect(awaitingAgentStart({ ...group, messages: [], pending: [sending] })).toBeNull();
    expect(
      awaitingAgentStart({
        ...group,
        messages: [],
        pending: [{ ...sending, mentionAgentIds: ['helper'] }],
      })
    ).not.toBeNull();
  });

  it('waits for no answer to a command', () => {
    expect(
      awaitingAgentStart({ ...base, messages: [sent('$ask', 1000, { body: '!reset' })] })
    ).toBeNull();
  });
});

describe('turn-end notices', () => {
  it('reads how the turn ended and why', () => {
    const read = (body: string) => turnEndNotice(message('$n', 'helper', body));
    expect(
      read(
        'I finished without replying. The turn was interrupted: Claude turn ended: error_during_execution'
      )
    ).toEqual({ outcome: 'interrupted', reason: null });
    expect(read('I finished without replying. The turn failed: Not signed in.')).toEqual({
      outcome: 'failed',
      reason: 'Not signed in.',
    });
    expect(read('I finished without replying. The turn failed.')).toEqual({
      outcome: 'failed',
      reason: null,
    });
    expect(read('I finished without replying.')).toEqual({ outcome: 'completed', reason: null });
    expect(
      read(
        'I finished without replying. The turn failed: Use !reset to start a fresh session, then send your message again. exceeds 30.000MB limit.'
      )
    ).toEqual({
      outcome: 'failed',
      reason:
        'Use !reset to start a fresh session, then send your message again. exceeds 30.000MB limit.',
    });
  });

  it('reads a stop at the usage limit as a failed turn, its notice the reason', () => {
    expect(
      turnEndNotice(
        message(
          '$n',
          'helper',
          "I stopped before finishing: Claude's usage limit for this account is used up.\n\nClaude said: You've hit your limit"
        )
      )
    ).toEqual({
      outcome: 'failed',
      reason:
        "Claude's usage limit for this account is used up.\n\nClaude said: You've hit your limit",
    });
  });

  it('leaves other messages alone', () => {
    expect(
      turnEndNotice(
        message('$n', 'helper', 'I finished without posting a reply. My last words were:\n\nHi')
      )
    ).toBeNull();
    expect(
      turnEndNotice(message('$n', 'helper', 'I finished without replying. Then more.'))
    ).toBeNull();
    expect(turnEndNotice(ask('$n'))).toBeNull();
  });

  it('matches the text the host posts', () => {
    const source = readFileSync(
      join(__dirname, '../../../../../packages/agent-providers/src/host/session-host.ts'),
      'utf8'
    );
    // The host posts only a failed turn now; the others are still read, for
    // the notices older hosts left in a chat's history.
    expect(source).toContain(`'${UNPOSTED_REPLY_MESSAGE} ${TURN_FAILED_PHRASE}.'`);
    expect(source).toContain(
      `\`${UNPOSTED_REPLY_MESSAGE} ${TURN_FAILED_PHRASE}:\\n\${rawError(detail.trim(), 1000)}\``
    );
    expect(source).toContain(
      `\`${UNPOSTED_REPLY_MESSAGE} ${TURN_FAILED_PHRASE}: \${failure.headline}\``
    );
    expect(source).toContain(`\`${USAGE_LIMIT_STOP_PHRASE} \${failure.headline}\``);
  });
});
