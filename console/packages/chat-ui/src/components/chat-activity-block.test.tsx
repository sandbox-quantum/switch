import type { ChatActivityItem } from '@switch-console/switch-client/contracts/activity';
import {
  type ChatMessage,
  DEVICE_UPDATE_REASON,
  DEVICE_UPDATE_STOP_TEXT,
  interruptedLabel,
  turnEndNotice,
} from '@switch-console/switch-client/contracts/chats';
import { groupTurns, type TurnActivity } from '@switch-console/switch-client/model/activity-join';
import type { AgentActivity } from '@switch-console/switch-client/stores/chat-activity-store';
import { act, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { withChatHost } from '../testing';
import {
  ChatActivityBlock,
  detailParts,
  splitEndReason,
  withInlineCode,
} from './chat-activity-block';
import { interruptedReplies } from './chat-timeline';

const at = (second: number) => new Date(Date.UTC(2026, 0, 1, 0, 0, second)).toISOString();
const NOW = Date.parse(at(30));

function row(
  itemId: string,
  status: string,
  { title = '', from = 0, to = from }: { title?: string; from?: number; to?: number } = {}
): ChatActivityItem {
  return {
    agentId: 'agent-a',
    sessionId: 's1',
    turnId: 't1',
    itemId,
    kind: itemId === 'turn' ? 'turn' : 'tool-activity',
    revision: 1,
    status,
    title,
    text: '',
    commandId: null,
    roomId: 'room-1',
    threadId: null,
    messageId: 'm1',
    occurredAt: at(to),
    createdAt: at(from),
    updatedAt: at(to),
  };
}

const activity = { reasoning: new Map(), toolDetails: new Map() } as unknown as AgentActivity;

function turnOf(items: ChatActivityItem[]): TurnActivity {
  return groupTurns(items, [])[0];
}

function show(turn: TurnActivity) {
  return render(
    withChatHost(
      <ChatActivityBlock
        activity={activity}
        turn={turn}
        withReasoning
        agent={{ id: 'agent-1', name: 'helper', uniqueName: null, iconUrl: null }}
        asker={{ name: 'helper', ownerName: null, ownedByViewer: true }}
        head={false}
        endReason={null}
        serverId="server"
      />
    )
  );
}

const rows = (el: HTMLElement) => [...el.querySelectorAll('[data-slot="work-log-row"]')];
const rowWith = (el: HTMLElement, text: string) =>
  rows(el).find((each) => each.textContent?.includes(text))!;
const has = (el: Element, slot: string) => el.querySelector(`[data-slot="${slot}"]`) !== null;

beforeEach(() => vi.useFakeTimers({ now: NOW }));
afterEach(() => vi.useRealTimers());

describe('thinking', () => {
  it('breathes and counts the seconds since the turn started', () => {
    const { container } = show(turnOf([row('turn', 'running', { from: 18 })]));
    const thinking = rowWith(container, 'Thinking…');
    expect(has(thinking, 'thinking-pulse')).toBe(true);
    expect(thinking.textContent).toBe('Thinking…12s');
    act(() => vi.advanceTimersByTime(3000));
    expect(rowWith(container, 'Thinking…').textContent).toBe('Thinking…15s');
  });

  it('counts from the latest finished tool call, not the turn start', () => {
    const { container } = show(
      turnOf([
        row('turn', 'running', { from: 0 }),
        row('tool1', 'completed', { title: 'Bash ls', from: 2, to: 25 }),
      ])
    );
    expect(rowWith(container, 'Thinking…').textContent).toBe('Thinking…5s');
  });

  it('holds still while the turn is only queued', () => {
    const { container } = show(turnOf([row('turn', 'queued', { from: 0 })]));
    const queued = rowWith(container, 'Queued…');
    expect(has(queued, 'thinking-pulse')).toBe(false);
    expect(has(queued, 'live-elapsed')).toBe(false);
  });
});

describe('a tool call', () => {
  it('spins and counts while it runs', () => {
    const { container } = show(
      turnOf([
        row('turn', 'running', { from: 0 }),
        row('tool1', 'in-progress', { title: 'Bash sleep 2 && echo step 3 done', from: 26 }),
      ])
    );
    const tool = rowWith(container, 'sleep 2');
    expect(has(tool, 'running-icon')).toBe(true);
    expect(has(tool, 'done-mark')).toBe(false);
    expect(tool.querySelector('.text-shimmer')).not.toBeNull();
    expect(tool.querySelector('[data-slot="live-elapsed"]')?.textContent).toBe('4s');
    expect(container.textContent).not.toContain('Thinking…');
  });

  it('carries a check and how long it took once done', () => {
    const { container } = show(
      turnOf([
        row('turn', 'completed', { from: 0 }),
        row('tool1', 'completed', { title: 'Bash sleep 2 && echo step 3 done', from: 3, to: 6 }),
      ])
    );
    const tool = rowWith(container, 'sleep 2');
    expect(has(tool, 'running-icon')).toBe(false);
    expect(tool.querySelector('.text-shimmer')).toBeNull();
    expect(tool.querySelector('[data-slot="done-mark"]')?.textContent).toBe('3s');
  });

  it('stays red and says it failed, with no check', () => {
    const { container } = show(
      turnOf([
        row('turn', 'completed', { from: 0 }),
        row('tool1', 'failed', { title: 'Bash git push', from: 3, to: 6 }),
      ])
    );
    const tool = rowWith(container, 'git push');
    expect(tool.textContent).toContain('Failed');
    expect(has(tool, 'done-mark')).toBe(false);
    expect(has(tool, 'running-icon')).toBe(false);
  });
});

describe('the folded tool calls', () => {
  it('stays still while the latest call, on its own line, spins', () => {
    const { container } = show(
      turnOf([
        row('turn', 'running', { from: 0 }),
        row('tool1', 'completed', { title: 'Bash ls', from: 1, to: 2 }),
        row('tool2', 'completed', { title: 'Bash pwd', from: 2, to: 3 }),
        row('tool3', 'in-progress', { title: 'Bash npm test', from: 4 }),
      ])
    );
    const group = rowWith(container, 'tool calls');
    expect(has(group, 'running-icon')).toBe(false);
    expect(group.querySelector('.text-shimmer')).toBeNull();
    expect(group.textContent).not.toContain('running');
    expect(has(group, 'done-mark')).toBe(true);
    const latest = rowWith(container, 'npm test');
    expect(has(latest, 'running-icon')).toBe(true);
    expect(latest.querySelector('.text-shimmer')).not.toBeNull();
    expect(container.querySelectorAll('[data-slot="running-icon"]')).toHaveLength(1);
  });

  it('says quietly, without spinning, when one of its own calls still runs', () => {
    const { container } = show(
      turnOf([
        row('turn', 'running', { from: 0 }),
        row('tool1', 'in-progress', { title: 'Bash npm test', from: 1 }),
        row('tool2', 'completed', { title: 'Bash ls', from: 2, to: 3 }),
        row('tool3', 'in-progress', { title: 'Bash sleep 5', from: 4 }),
      ])
    );
    const group = rowWith(container, 'tool calls');
    expect(group.textContent).toContain('2 tool calls');
    expect(group.textContent).toContain('1 running');
    expect(has(group, 'running-icon')).toBe(false);
    expect(group.querySelector('.text-shimmer')).toBeNull();
    expect(has(group, 'done-mark')).toBe(false);
  });

  it('carries a check once every call is done', () => {
    const { container } = show(
      turnOf([
        row('turn', 'completed', { from: 0 }),
        row('tool1', 'completed', { title: 'Bash ls', from: 1, to: 2 }),
        row('tool2', 'completed', { title: 'Bash pwd', from: 2, to: 3 }),
        row('tool3', 'completed', { title: 'Bash echo done', from: 3, to: 4 }),
      ])
    );
    const group = rowWith(container, 'tool calls');
    expect(group.textContent).not.toContain('running');
    expect(has(group, 'running-icon')).toBe(false);
    expect(has(group, 'done-mark')).toBe(true);
  });

  it('keeps the check off when a call in it failed', () => {
    const { container } = show(
      turnOf([
        row('turn', 'completed', { from: 0 }),
        row('tool1', 'failed', { title: 'Bash git push', from: 1, to: 2 }),
        row('tool2', 'completed', { title: 'Bash ls', from: 2, to: 3 }),
      ])
    );
    const group = rowWith(container, 'tool call');
    expect(has(group, 'done-mark')).toBe(false);
    expect(group.textContent).not.toContain('Failed');
  });
});

describe('a room that shows only that its agents work', () => {
  const blanked = (item: ChatActivityItem): ChatActivityItem => ({
    ...item,
    title: 'Working…',
    blanked: true,
  });

  it('shows one Working… line, with no count of the calls behind it', () => {
    const { container } = show(
      turnOf([
        row('turn', 'running', { from: 0 }),
        blanked(row('tool1', 'completed', { from: 1, to: 2 })),
        blanked(row('tool2', 'completed', { from: 2, to: 3 })),
        blanked(row('tool3', 'in-progress', { from: 4 })),
      ])
    );
    expect(container.textContent).not.toContain('tool call');
    expect(rows(container)).toHaveLength(1);
    const latest = rowWith(container, 'Working…');
    expect(has(latest, 'running-icon')).toBe(true);
  });

  it('folds a blank step among others into the count as usual', () => {
    const { container } = show(
      turnOf([
        row('turn', 'completed', { from: 0 }),
        row('tool1', 'completed', { title: 'Bash ls', from: 1, to: 2 }),
        blanked(row('tool2', 'completed', { from: 2, to: 3 })),
        row('tool3', 'completed', { title: 'Bash pwd', from: 3, to: 4 }),
      ])
    );
    expect(rowWith(container, 'tool calls').textContent).toContain('2 tool calls');
  });

  it('carries a check once the latest step is done, and opens to nothing', () => {
    const { container } = show(
      turnOf([
        row('turn', 'completed', { from: 0 }),
        blanked(row('tool1', 'completed', { from: 1, to: 2 })),
        blanked(row('tool2', 'completed', { from: 2, to: 3 })),
      ])
    );
    const latest = rowWith(container, 'Working…');
    expect(has(latest, 'done-mark')).toBe(true);
    expect(latest.querySelector('button')).toBeNull();
    expect(container.textContent).not.toContain('tool call');
  });
});

describe('a failed turn’s reason', () => {
  it('splits the headline from the details, and the details into words, quotes and code', () => {
    const reason =
      'Claude is overloaded.\n\nClaude said:\n> Busy.\n> Try later.\n\n```\nAPI Error: 529 {"x":1}\n```';
    const { headline, details } = splitEndReason(reason);
    expect(headline).toBe('Claude is overloaded.');
    expect(detailParts(details!)).toEqual([
      { kind: 'text', text: 'Claude said:' },
      { kind: 'quote', text: 'Busy.\nTry later.' },
      { kind: 'code', text: 'API Error: 529 {"x":1}' },
    ]);
    expect(splitEndReason('Not signed in.')).toEqual({ headline: 'Not signed in.', details: null });
  });

  it('heads an error that came as it was with its own text', () => {
    expect(splitEndReason('> Tool runner crashed')).toEqual({
      headline: 'Tool runner crashed',
      details: '> Tool runner crashed',
    });
  });
});

describe('withInlineCode', () => {
  it('sets backticked spans as code', () => {
    const { container } = render(<p>{withInlineCode('Use `!reset` to start again.')}</p>);
    expect(container.querySelector('code')?.textContent).toBe('!reset');
    expect(container.textContent).toBe('Use !reset to start again.');
  });
});

describe('a reply stopped by an update to its cloud device', () => {
  it('ends with the warning bar, and no Stopped row, when Switch says why on the turn', () => {
    const updated = show(
      turnOf([{ ...row('turn', 'interrupted', { from: 0 }), reason: DEVICE_UPDATE_REASON }])
    );
    const bar = updated.container.querySelector('[data-testid="interrupted-bar"]');
    expect(bar?.textContent).toBe('Interrupted: your cloud device restarted for an update.');
    // Never colour alone: a bar at its left, in both apps.
    expect(bar?.className).toContain('border-l-4');
    expect(bar?.className).toContain('border-l-foreground-warning');
    expect(updated.container.textContent).not.toContain('Stopped');
    expect(updated.container.textContent).not.toContain(DEVICE_UPDATE_REASON);
    updated.unmount();

    const stopped = show(turnOf([row('turn', 'interrupted', { from: 0 })]));
    expect(stopped.container.textContent).toContain('Stopped');
    expect(stopped.container.querySelector('[data-testid="interrupted-bar"]')).toBeNull();
  });

  it("reads Switch's notice in the room, in italics or not, and the host's", () => {
    const agentSaid = (body: string) =>
      ({ sender: { kind: 'agent', agentId: 'a1' }, body }) as unknown as ChatMessage;
    for (const body of [
      '_Interrupted: your cloud device restarted for an update._',
      'Interrupted: your cloud device restarted for an update.',
      `I finished without replying. The turn was interrupted: ${DEVICE_UPDATE_REASON}`,
    ])
      expect(turnEndNotice(agentSaid(body))).toEqual({
        outcome: 'interrupted',
        reason: DEVICE_UPDATE_REASON,
      });
    expect(
      turnEndNotice(
        agentSaid('I finished without replying. The turn was interrupted: aborted by user')
      )
    ).toEqual({ outcome: 'interrupted', reason: null });
    expect(interruptedLabel(DEVICE_UPDATE_REASON)).toBe(DEVICE_UPDATE_STOP_TEXT);
    expect(interruptedLabel(null)).toBe('Stopped');
  });

  it("mutes the stopped reply's last line: the agent's message just before the notice", () => {
    const said = (id: string, kind: 'agent' | 'human', body: string) =>
      ({
        messageId: id,
        sender: { kind, agentId: kind === 'agent' ? 'a1' : null },
        body,
      }) as unknown as ChatMessage;
    const messages = [
      said('m1', 'human', 'Summarise my open PRs please'),
      said('m2', 'agent', 'Here are your open PRs:\n1. one\n2. two'),
      said('m3', 'agent', '_Interrupted: your cloud device restarted for an update._'),
      said('m4', 'human', 'Please carry on'),
      said('m5', 'agent', '3. three. That is all.'),
    ];
    expect([...interruptedReplies(messages)]).toEqual([['m2', 'm3']]);
    // Another agent's reply between them: still that agent's own reply.
    const interleaved = [
      said('m1', 'human', 'Summarise my open PRs please'),
      said('m2', 'agent', 'Here are your open PRs:'),
      {
        ...said('m2b', 'agent', 'Release notes:'),
        sender: { kind: 'agent', agentId: 'a2' },
      } as ChatMessage,
      said('m3', 'agent', '_Interrupted: your cloud device restarted for an update._'),
    ];
    expect([...interruptedReplies(interleaved)]).toEqual([['m2', 'm3']]);
    // A person's message between: not that reply.
    expect(
      interruptedReplies([
        said('m2', 'agent', 'Here are your open PRs:'),
        said('m4', 'human', 'Please carry on'),
        said('m3', 'agent', '_Interrupted: your cloud device restarted for an update._'),
      ]).size
    ).toBe(0);
  });
});
