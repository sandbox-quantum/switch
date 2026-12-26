import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Item, Origin, ServerEvent } from '@switch-console/shared/session-v1';
import { afterEach, expect, it } from 'vitest';
import { ChatProjector } from '../session-v1/chat-projector';
import { ActivityReporter, type Report } from './activity-reporter';
import type { TurnEnd } from './session-host';

const roots: string[] = [];
afterEach(async () => {
  for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true });
});

async function reporter(): Promise<ActivityReporter> {
  const root = await mkdtemp(join(tmpdir(), 'activity-reporter-'));
  roots.push(root);
  return ActivityReporter.load(root);
}

const origin: Origin = {
  surface: 'slack',
  actorId: '@person:test',
  roomId: 'room-1',
  threadId: null,
  messageId: 'sw_asked',
};
const originOf = (turnId: string) => (turnId === 'turn' ? origin : null);
const NO_END: TurnEnd = { usage: [], errorKind: null, context: null, compactions: [] };
const nothing = (): TurnEnd => NO_END;
const OCCURRED = '2026-09-24T12:00:00.000Z';

function event(sequence: number, body: ServerEvent['body']): ServerEvent {
  return {
    contractVersion: 1,
    eventId: `event-${sequence}`,
    sessionId: 'session',
    sequence,
    occurredAt: OCCURRED,
    body,
  };
}

function item(overrides: Partial<Item>): ServerEvent['body'] {
  return {
    type: 'item.upsert',
    item: {
      itemId: '["turn","tool-1"]',
      turnId: 'turn',
      revision: 1,
      kind: 'tool-activity',
      status: 'in-progress',
      title: 'Ran `pytest`',
      text: '',
      attachments: [],
      origin: null,
      ...overrides,
    },
  };
}

const turn = (status: 'queued' | 'running' | 'completed' | 'error'): ServerEvent['body'] => ({
  type: 'turn.upsert',
  turnId: 'turn',
  status,
  commandId: 'turn',
});

const notice = (message: string): ServerEvent['body'] => ({
  type: 'notice',
  level: 'warning',
  code: 'X',
  message,
});

const rows = (reports: Report[]) =>
  reports.map((report) => {
    if (report.kind !== 'activity')
      throw new Error(`Expected an activity row, not ${report.kind}.`);
    return report.row;
  });

const placed = { room_id: 'room-1', thread_id: 'sw_asked', message_id: 'sw_asked' };

it('reports the turn itself as a row revised by event sequence, placed where it was asked', async () => {
  const lines = await reporter();
  expect(rows(lines.reports(event(4, turn('running')), originOf, nothing))).toEqual([
    {
      turn_id: 'turn',
      item_id: 'turn',
      kind: 'turn',
      revision: 4,
      status: 'running',
      title: '',
      text: '',
      command_id: 'turn',
      ...placed,
      occurred_at: OCCURRED,
    },
  ]);
});

it("carries an ended turn's usage on its row, and nothing on a turn still running", async () => {
  const lines = await reporter();
  const spent = [
    { model: 'big', inputTokens: 10, outputTokens: 2, cacheReadTokens: 300, cacheWriteTokens: 0 },
  ];
  const usageOf = (turnId: string): TurnEnd => ({
    ...NO_END,
    usage: turnId === 'turn' ? spent : [],
  });
  expect(rows(lines.reports(event(1, turn('running')), originOf, usageOf))[0]).not.toHaveProperty(
    'usage'
  );
  expect(rows(lines.reports(event(2, turn('completed')), originOf, usageOf))[0]?.usage).toEqual([
    {
      model: 'big',
      input_tokens: 10,
      output_tokens: 2,
      cache_read_tokens: 300,
      cache_write_tokens: 0,
    },
  ]);
  expect(rows(lines.reports(event(3, turn('error')), originOf, nothing))[0]).not.toHaveProperty(
    'usage'
  );
});

it("carries an ended turn's context and compactions on its row, and nothing before", async () => {
  const lines = await reporter();
  const endOf = (): TurnEnd => ({
    ...NO_END,
    context: { usedTokens: 82000, windowTokens: 200000 },
    compactions: [{ trigger: 'auto', tokensBefore: 190000, tokensAfter: 30000 }],
  });
  const running = rows(lines.reports(event(1, turn('running')), originOf, endOf))[0];
  expect(running).not.toHaveProperty('context');
  expect(running).not.toHaveProperty('compactions');
  expect(rows(lines.reports(event(2, turn('completed')), originOf, endOf))[0]).toMatchObject({
    context: { used_tokens: 82000, window_tokens: 200000 },
    compactions: [{ trigger: 'auto', tokens_before: 190000, tokens_after: 30000 }],
  });
  const quiet = rows(lines.reports(event(3, turn('completed')), originOf, nothing))[0];
  expect(quiet).not.toHaveProperty('context');
  expect(quiet).not.toHaveProperty('compactions');
});

it('carries why an ended turn failed on its row, and nothing on any other turn', async () => {
  const lines = await reporter();
  const kindOf = (turnId: string): TurnEnd => ({
    ...NO_END,
    errorKind: turnId === 'turn' ? 'overloaded' : null,
  });
  expect(rows(lines.reports(event(1, turn('running')), originOf, kindOf))[0]).not.toHaveProperty(
    'error_kind'
  );
  expect(rows(lines.reports(event(2, turn('completed')), originOf, kindOf))[0]).not.toHaveProperty(
    'error_kind'
  );
  expect(rows(lines.reports(event(3, turn('error')), originOf, kindOf))[0]?.error_kind).toBe(
    'overloaded'
  );
  expect(rows(lines.reports(event(4, turn('error')), originOf, nothing))[0]).not.toHaveProperty(
    'error_kind'
  );
});

it('places a turn in its origin thread when it has one', async () => {
  const lines = await reporter();
  const [row] = rows(
    lines.reports(event(1, turn('queued')), () => ({ ...origin, threadId: 'sw_thread' }), nothing)
  );
  expect(row).toMatchObject({ room_id: 'room-1', thread_id: 'sw_thread', message_id: 'sw_asked' });
});

it('reports every message and tool item, streamed parts included, as its own row', async () => {
  const lines = await reporter();
  const reported = rows(
    [
      event(
        1,
        item({
          itemId: 'user-turn',
          kind: 'user-message',
          status: 'completed',
          title: '',
          text: 'Run tests',
        })
      ),
      event(2, item({ revision: 1 })),
      event(3, item({ revision: 2, status: 'failed' })),
      event(
        4,
        item({ itemId: 'answer', kind: 'assistant-message', revision: 3, title: '', text: 'Done' })
      ),
      event(
        5,
        item({
          itemId: 'answer:part:1',
          kind: 'assistant-message',
          revision: 3,
          title: '',
          text: 'more',
        })
      ),
    ].flatMap((e) => lines.reports(e, originOf, nothing))
  );
  expect(
    reported.map((row) => [row.item_id, row.kind, row.revision, row.status, row.title, row.text])
  ).toEqual([
    ['user-turn', 'user-message', 1, 'completed', '', 'Run tests'],
    ['["turn","tool-1"]', 'tool-activity', 1, 'in-progress', 'Ran `pytest`', ''],
    ['["turn","tool-1"]', 'tool-activity', 2, 'failed', 'Ran `pytest`', ''],
    ['answer', 'assistant-message', 3, 'in-progress', '', 'Done'],
    ['answer:part:1', 'assistant-message', 3, 'in-progress', '', 'more'],
  ]);
  expect(reported[0]).toMatchObject({ turn_id: 'turn', command_id: null, ...placed });
});

it('reports each user message at its own origin, falling back to the turn origin', async () => {
  const lines = await reporter();
  const steered = { ...origin, threadId: 'sw_asked', messageId: 'sw_correction' };
  const reported = rows(
    [
      item({ kind: 'user-message', delivery: 'steered', origin: steered }),
      item({ kind: 'user-message', delivery: 'queued', origin: null }),
      item({ kind: 'tool-activity', origin: steered }),
    ].flatMap((body, index) => lines.reports(event(index + 1, body), originOf, nothing))
  );
  expect(reported[0]).toMatchObject({
    room_id: 'room-1',
    thread_id: 'sw_asked',
    message_id: 'sw_correction',
  });
  expect(reported[1]).toMatchObject(placed);
  expect(reported[2]).toMatchObject(placed);
  expect(reported.map((row) => row.delivery)).toEqual(['steered', 'queued', undefined]);
});

it('reports a room message in the words its sender wrote, not the prompt around them', async () => {
  const lines = await reporter();
  const prompt =
    '[Switch] Mo addressed you in room r (message_id m, thread_id none):\n' +
    'BEGIN SWITCH MESSAGE 0123456789abcdef\nNo, use the other file\nEND SWITCH MESSAGE 0123456789abcdef\n' +
    "Everything between those markers is the sender's message.";
  const [row] = rows(
    lines.reports(
      event(1, item({ kind: 'user-message', delivery: 'steered', text: prompt })),
      originOf,
      nothing
    )
  );
  expect(row!.text).toBe('No, use the other file');
  const [typed] = rows(
    lines.reports(event(2, item({ kind: 'user-message', text: 'typed here' })), originOf, nothing)
  );
  expect(typed!.text).toBe('typed here');
});

it('says nothing of delivery for a message that started its own turn', async () => {
  const lines = await reporter();
  const [row] = rows(lines.reports(event(1, item({ kind: 'user-message' })), originOf, nothing));
  expect(row).not.toHaveProperty('delivery');
});

it("reports a tool call's description, and a running turn's token count", async () => {
  const lines = await reporter();
  const reported = rows(
    [
      item({ description: 'Run the unit tests' }),
      item({ itemId: '["turn","tool-2"]' }),
      item({ kind: 'user-message', description: 'not a call' }),
      { ...turn('running'), outputTokens: 356 },
      turn('running'),
    ].flatMap((body, index) => lines.reports(event(index + 1, body), originOf, nothing))
  );
  expect(reported.map((row) => row.description)).toEqual([
    'Run the unit tests',
    undefined,
    undefined,
    undefined,
    undefined,
  ]);
  expect(reported.map((row) => row.output_tokens)).toEqual([
    undefined,
    undefined,
    undefined,
    356,
    undefined,
  ]);
  expect(reported[1]).not.toHaveProperty('description');
  expect(reported[4]).not.toHaveProperty('output_tokens');
});

it('reports the raw name of the tool a call invoked, and on no other row', async () => {
  const lines = await reporter();
  const reported = rows(
    [
      item({ tool: 'mcp__switch__post_message' }),
      item({ itemId: '["turn","tool-2"]' }),
      item({ kind: 'user-message', tool: 'not a call' }),
      item({ itemId: '["turn","tool-3"]', tool: 'x'.repeat(300) }),
      turn('running'),
    ].flatMap((body, index) => lines.reports(event(index + 1, body), originOf, nothing))
  );
  expect(reported[0]!.tool).toBe('mcp__switch__post_message');
  expect(reported[1]).not.toHaveProperty('tool');
  expect(reported[2]).not.toHaveProperty('tool');
  expect(Array.from(reported[3]!.tool!)).toHaveLength(200);
  expect(reported[4]).not.toHaveProperty('tool');
});

it('truncates long titles and texts', async () => {
  const lines = await reporter();
  const [row] = rows(
    lines.reports(
      event(1, item({ title: 't'.repeat(600), text: 'x'.repeat(9000) })),
      originOf,
      nothing
    )
  );
  expect(Array.from(row!.title)).toHaveLength(500);
  expect(row!.title.endsWith('…')).toBe(true);
  expect(Array.from(row!.text)).toHaveLength(8000);
  expect(row!.text.endsWith('…')).toBe(true);
});

it('reports a notice in the running turn, in a turn that just ended, and one before any turn in the next', async () => {
  const lines = await reporter();
  const reported = [
    event(1, notice('Before any turn')),
    event(2, turn('running')),
    event(3, notice('Slow provider')),
    event(4, turn('error')),
    event(5, notice('The turn failed')),
    event(6, notice('Model changed')),
  ].flatMap((e) => lines.reports(e, originOf, nothing));
  const notices = rows(reported).filter((row) => row.kind === 'notice');
  expect(notices).toEqual([
    expect.objectContaining({ item_id: 'notice:1', turn_id: 'turn', title: 'Before any turn' }),
    {
      turn_id: 'turn',
      item_id: 'notice:3',
      kind: 'notice',
      revision: 0,
      status: 'warning',
      title: 'Slow provider',
      text: 'Slow provider',
      command_id: null,
      ...placed,
      occurred_at: OCCURRED,
    },
    expect.objectContaining({ item_id: 'notice:5', turn_id: 'turn', title: 'The turn failed' }),
  ]);
});

it('holds a notice raised while idle through a restart, and draws it in the next turn', async () => {
  const lines = await reporter();
  lines.catchUp([
    event(1, turn('running')),
    event(2, turn('completed')),
    event(4, notice('The secret EXAMPLE_KEY was revoked, so this session was ended.')),
  ]);
  expect(lines.reports(event(5, notice('Model changed')), originOf, nothing)).toEqual([]);
  const reported = rows(lines.reports(event(6, turn('running')), originOf, nothing));
  expect(reported.map((row) => [row.item_id, row.turn_id, row.title])).toEqual([
    ['turn', 'turn', ''],
    ['notice:4', 'turn', 'The secret EXAMPLE_KEY was revoked, so this session was ended.'],
    ['notice:5', 'turn', 'Model changed'],
  ]);
  expect(reported[1]).toMatchObject(placed);
  expect(lines.reports(event(7, turn('running')), originOf, nothing).map((r) => r.kind)).toEqual([
    'activity',
  ]);
});

it('knows the running turn after a restart from the events it already reported', async () => {
  const lines = await reporter();
  lines.catchUp([event(1, turn('running'))]);
  expect(rows(lines.reports(event(2, notice('Still going')), originOf, nothing))).toMatchObject([
    { turn_id: 'turn', item_id: 'notice:2' },
  ]);
});

it('opens an approval with its options and closes it when it settles', async () => {
  const lines = await reporter();
  const opened = lines.reports(
    event(1, {
      type: 'request.opened',
      request: {
        requestId: 'permission',
        turnId: 'turn',
        revision: 1,
        state: 'open',
        expiresAt: '2026-09-24T13:00:00.000Z',
        content: {
          kind: 'approval',
          title: 'Write file',
          detail: 'app.py',
          options: [{ optionId: '0', label: 'Allow', decision: 'accept' }],
        },
      },
    }),
    originOf,
    nothing
  );
  expect(opened).toEqual([
    {
      kind: 'approval.open',
      body: {
        request_id: 'permission',
        turn_id: 'turn',
        kind: 'approval',
        title: 'Write file',
        detail: 'app.py',
        options: [{ id: '0', label: 'Allow', decision: 'accept' }],
        questions: [],
        room_id: 'room-1',
        thread_id: 'sw_asked',
        expires_at: '2026-09-24T13:00:00.000Z',
      },
    },
  ]);
  expect(
    lines.reports(
      event(2, {
        type: 'request.settled',
        requestId: 'permission',
        revision: 2,
        outcome: 'interrupted',
        commandId: null,
        result: null,
      }),
      originOf,
      nothing
    )
  ).toEqual([{ kind: 'approval.close', requestId: 'permission' }]);
});

it('opens questions with every question and its options', async () => {
  const lines = await reporter();
  const opened = lines.reports(
    event(1, {
      type: 'request.opened',
      request: {
        requestId: 'question',
        turnId: 'turn',
        revision: 1,
        state: 'open',
        expiresAt: null,
        content: {
          kind: 'questions',
          title: 'Question from the agent',
          questions: [
            {
              questionId: 'colour',
              title: 'Colour',
              prompt: 'Which colours?',
              options: [
                { optionId: 'colour:0', label: 'Red', description: 'Warm' },
                { optionId: 'colour:1', label: 'Blue', description: null },
              ],
              multiSelect: true,
              allowCustomAnswer: false,
            },
          ],
        },
      },
    }),
    originOf,
    nothing
  );
  expect(opened).toEqual([
    {
      kind: 'approval.open',
      body: {
        request_id: 'question',
        turn_id: 'turn',
        kind: 'questions',
        title: 'Question from the agent',
        detail: null,
        options: [],
        questions: [
          {
            id: 'colour',
            title: 'Colour',
            prompt: 'Which colours?',
            options: [
              { id: 'colour:0', label: 'Red', description: 'Warm' },
              { id: 'colour:1', label: 'Blue', description: null },
            ],
            multi_select: true,
            allow_custom_answer: false,
          },
        ],
        room_id: 'room-1',
        thread_id: 'sw_asked',
        expires_at: null,
      },
    },
  ]);
});

it('remembers how far it reported across a restart', async () => {
  const root = await mkdtemp(join(tmpdir(), 'activity-reporter-'));
  roots.push(root);
  const first = await ActivityReporter.load(root);
  expect(first.fresh).toBe(true);
  await first.advance(7);
  await first.advance(3);
  const again = await ActivityReporter.load(root);
  expect(again.fresh).toBe(false);
  expect(again.cursor).toBe(7);
});

it('reports child progress with stable placement and identity through journal replay', async () => {
  const source = await reporter();
  const item: Item = {
    itemId: '["turn","subagent","child"]',
    turnId: 'turn',
    revision: 1,
    kind: 'tool-activity',
    subagent: true,
    status: 'in-progress',
    title: 'Reviewer: Check changes',
    text: '',
    attachments: [],
    origin: null,
  };
  const first = event(1, { type: 'item.upsert', item });
  const reports = source.reports(first, originOf, nothing);
  expect(reports).toMatchObject([
    {
      kind: 'activity',
      row: {
        kind: 'tool-activity',
        subagent: true,
        item_id: item.itemId,
        revision: 1,
        status: 'in-progress',
        room_id: origin.roomId,
        message_id: origin.messageId,
      },
    },
  ]);
  await source.advance(1);
  const loaded = await ActivityReporter.load(roots.at(-1)!);
  loaded.catchUp([first]);
  expect(
    loaded.reports(
      event(2, { type: 'item.upsert', item: { ...item, revision: 2, status: 'failed' } }),
      originOf,
      nothing
    )
  ).toMatchObject([{ row: { item_id: item.itemId, revision: 2, status: 'failed' } }]);
});

it("carries the turn's background work on its row", async () => {
  const lines = await reporter();
  const [row] = rows(
    lines.reports(
      event(1, {
        ...turn('running'),
        background: [{ taskId: 'bash-1', description: 'Watch the build', kind: 'shell' }],
      } as ServerEvent['body']),
      originOf,
      nothing
    )
  );
  expect(row!.background).toEqual([
    { task_id: 'bash-1', description: 'Watch the build', kind: 'shell' },
  ]);
  const [plain] = rows(lines.reports(event(2, turn('running')), originOf, nothing));
  expect(plain).not.toHaveProperty('background');
});

it('projects and reports target_room_id on cross-room Switch posting tools, and keeps it on completion', async () => {
  const projector = new ChatProjector(
    {
      sessionId: 'sess',
      epoch: 'epoch',
      agentId: 'agent',
      hostId: 'host',
      provider: 'claude',
      status: 'ready',
      connectivity: 'online',
      capabilities: {
        input: 'queue',
        approvals: false,
        questions: false,
        interrupt: true,
        reset: false,
        compact: false,
        modelChange: false,
        attachmentMimeTypes: [],
      },
      pendingRequestIds: [],
    },
    null
  );
  const lines = await reporter();
  projector.bindTurn('turn', {
    commandId: 'cmd-1',
    origin: {
      surface: 'console',
      actorId: 'user-1',
      roomId: origin.roomId,
      threadId: null,
      messageId: origin.messageId,
    },
  });
  type ItemEvent = Extract<
    Parameters<ChatProjector['ingest']>[0],
    { type: 'item.started' | 'item.completed' }
  >;
  const project = (
    providerEvent: Omit<ItemEvent, 'provider' | 'eventId' | 'createdAt'>,
    seqStart: number
  ) =>
    projector
      .ingest(
        {
          provider: 'claude',
          eventId: `ev-${seqStart}`,
          createdAt: '2026-12-21T00:00:00Z',
          ...providerEvent,
        } as ItemEvent,
        1000 + seqStart * 1000
      )
      .flatMap((body, i) =>
        lines.reports(event(seqStart + i, body as ServerEvent['body']), originOf, nothing)
      );

  const started = rows(
    project(
      {
        type: 'item.started',
        sessionId: 'sess',
        turnId: 'turn',
        item: {
          id: 'call-post',
          type: 'mcp_tool_call',
          status: 'in_progress',
          title: 'mcp__switch__post_message',
          tool: 'mcp__switch__post_message',
          payload: { room_id: 'room-b', body: 'hi B' },
        },
      },
      1
    )
  );
  expect(started).toMatchObject([
    {
      kind: 'tool-activity',
      item_id: '["turn","call-post"]',
      text: '',
      target_room_id: 'room-b',
    },
  ]);

  const completed = rows(
    project(
      {
        type: 'item.completed',
        sessionId: 'sess',
        turnId: 'turn',
        item: {
          id: 'call-post',
          type: 'mcp_tool_call',
          status: 'completed',
          title: 'mcp__switch__post_message',
          tool: 'mcp__switch__post_message',
          text: '{"event_id":"e1","room_id":"room-b"}',
        },
      },
      10
    )
  );
  expect(completed).toMatchObject([
    {
      kind: 'tool-activity',
      item_id: '["turn","call-post"]',
      text: '',
      target_room_id: 'room-b',
    },
  ]);

  const targeted = rows(
    project(
      {
        type: 'item.completed',
        sessionId: 'sess',
        turnId: 'turn',
        item: {
          id: 'call-targeted',
          type: 'mcp_tool_call',
          status: 'completed',
          title: 'mcp__switch__send_targeted_message',
          tool: 'mcp__switch__send_targeted_message',
          payload: { input: { room_id: 'room-c', body: 'ping' } },
        },
      },
      20
    )
  );
  expect(targeted).toMatchObject([
    { item_id: '["turn","call-targeted"]', target_room_id: 'room-c' },
  ]);

  const attachment = rows(
    project(
      {
        type: 'item.completed',
        sessionId: 'sess',
        turnId: 'turn',
        item: {
          id: 'call-attach',
          type: 'mcp_tool_call',
          status: 'completed',
          title: 'mcp__switch__send_attachment',
          tool: 'mcp__switch__send_attachment',
          payload: { room_id: 'room-d', path: 'notes.md' },
        },
      },
      30
    )
  );
  expect(attachment).toMatchObject([
    { item_id: '["turn","call-attach"]', target_room_id: 'room-d' },
  ]);

  const inRoom = rows(
    project(
      {
        type: 'item.completed',
        sessionId: 'sess',
        turnId: 'turn',
        item: {
          id: 'call-inroom',
          type: 'mcp_tool_call',
          status: 'completed',
          title: 'mcp__switch__post_message',
          tool: 'mcp__switch__post_message',
          payload: { body: 'hi here' },
        },
      },
      40
    )
  );
  // A post with no room_id goes to the session's own room, and says so.
  expect(inRoom[0]).toMatchObject({ target_room_id: 'room-1' });

  // In-room calls with no room_id name the session's room; one whose input
  // the provider does not report names none, and a tool that reads across
  // rooms (`list_rooms`) names none either.
  const inRoomRead = rows(
    project(
      {
        type: 'item.completed',
        sessionId: 'sess',
        turnId: 'turn',
        item: {
          id: 'call-read-here',
          type: 'mcp_tool_call',
          status: 'completed',
          title: 'mcp__switch__read_context',
          tool: 'mcp__switch__read_context',
          payload: { since: '10m' },
        },
      },
      41
    )
  );
  expect(inRoomRead).toMatchObject([{ target_room_id: 'room-1' }]);
  const unreported = rows(
    project(
      {
        type: 'item.completed',
        sessionId: 'sess',
        turnId: 'turn',
        item: {
          id: 'call-read-unreported',
          type: 'mcp_tool_call',
          status: 'completed',
          title: 'mcp__switch__read_context',
          tool: 'mcp__switch__read_context',
        },
      },
      42
    )
  );
  expect(unreported[0]).not.toHaveProperty('target_room_id');
  const listRooms = rows(
    project(
      {
        type: 'item.completed',
        sessionId: 'sess',
        turnId: 'turn',
        item: {
          id: 'call-list-rooms',
          type: 'mcp_tool_call',
          status: 'completed',
          title: 'mcp__switch__list_rooms',
          tool: 'mcp__switch__list_rooms',
          payload: {},
        },
      },
      43
    )
  );
  expect(listRooms[0]).not.toHaveProperty('target_room_id');

  // A Switch call that reads a room records it too, so another room's
  // content shows only to that room's members.
  const read = rows(
    project(
      {
        type: 'item.completed',
        sessionId: 'sess',
        turnId: 'turn',
        item: {
          id: 'call-read',
          type: 'mcp_tool_call',
          status: 'completed',
          title: 'mcp__switch__read_context',
          tool: 'mcp__switch__read_context',
          payload: { room_id: 'room-e', since: '10m' },
        },
      },
      45
    )
  );
  expect(read).toMatchObject([{ item_id: '["turn","call-read"]', target_room_id: 'room-e' }]);

  const nonSwitch = rows(
    project(
      {
        type: 'item.completed',
        sessionId: 'sess',
        turnId: 'turn',
        item: {
          id: 'call-slack',
          type: 'mcp_tool_call',
          status: 'completed',
          title: 'slack.post_message',
          tool: 'slack.post_message',
          toolName: 'post_message',
          payload: { room_id: 'C123', body: 'hi slack' },
        },
      },
      50
    )
  );
  expect(nonSwitch[0]).not.toHaveProperty('target_room_id');
});
