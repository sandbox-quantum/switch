import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '../contracts/chats';
import { isAgentConfirmNoticeResolved, parseAgentConfirmNotice } from './agent-confirm-notice';

function msg(senderKind: 'human' | 'system', body: string): ChatMessage {
  return {
    messageId: 'm1',
    seq: 2,
    roomId: 'room-1',
    sentAt: '2026-12-03T15:00:00Z',
    sender: {
      clientId: 'c',
      name: senderKind === 'human' ? 'Alex' : '',
      kind: senderKind,
      agentId: null,
      userId: senderKind === 'human' ? 'u1' : null,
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
  };
}

describe('parseAgentConfirmNotice', () => {
  it('parses an !agent-change confirm + drop notice', () => {
    const body = [
      '🛠️ **Switch Buddy** asks to give **Stay on Track** access to a service:',
      '',
      '- use Alex’s `github` connection, access `read`',
      '- reaching `repositories: org/repo`',
      '',
      'Nothing has changed yet. Only the owner, Alex, can make it so, by sending `!agent-change stay-on-track confirm` here within 2 minutes, or drop it with `!agent-change stay-on-track drop`; otherwise it lapses.',
    ].join('\n');

    expect(parseAgentConfirmNotice(body)).toEqual({
      kind: 'change',
      agentName: 'stay-on-track',
      confirmCommand: '!agent-change stay-on-track confirm',
      dropCommand: '!agent-change stay-on-track drop',
    });
  });

  it('parses a !delete-agent confirm notice without drop command', () => {
    const body =
      'This permanently deletes **Helper**. To go ahead, send `!delete-agent helper confirm` within 2 minutes.';
    expect(parseAgentConfirmNotice(body)).toEqual({
      kind: 'delete',
      agentName: 'helper',
      confirmCommand: '!delete-agent helper confirm',
      dropCommand: null,
    });
  });

  it('returns null for ordinary system notices', () => {
    expect(parseAgentConfirmNotice('Alex joined the room.')).toBeNull();
  });
});

describe('isAgentConfirmNoticeResolved', () => {
  const notice = {
    kind: 'change' as const,
    agentName: 'stay-on-track',
    confirmCommand: '!agent-change stay-on-track confirm',
    dropCommand: '!agent-change stay-on-track drop',
  };

  it('is false when no later message settles it', () => {
    expect(isAgentConfirmNoticeResolved(notice, [msg('human', 'looks good')])).toBe(false);
  });

  it('is true once the confirm or drop command is sent or the system confirms/drops it', () => {
    expect(
      isAgentConfirmNoticeResolved(notice, [msg('human', '!agent-change stay-on-track confirm')])
    ).toBe(true);
    expect(
      isAgentConfirmNoticeResolved(notice, [msg('human', '!agent-change stay-on-track drop')])
    ).toBe(true);
    expect(
      isAgentConfirmNoticeResolved(notice, [
        msg('system', 'Dropped the change switch-buddy asked for. Nothing was changed.'),
      ])
    ).toBe(true);
  });
});
