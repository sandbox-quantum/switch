import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Session } from '@switch-console/shared/session-v1';
import { describe, expect, it } from 'vitest';
import type { ProviderRuntimeEvent } from '../events';
import { Redactions } from '../host/redaction';
import type { ToolDetailParts } from '../host/tool-detail-buffer';
import { ChatProjector } from './chat-projector';
import { EventOutbox } from './event-outbox';

const session = (provider: Session['provider']): Session => ({
  sessionId: 'session',
  epoch: 'epoch',
  agentId: 'agent',
  hostId: 'host',
  provider,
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
});
const context = {
  commandId: 'command',
  origin: {
    surface: 'mattermost' as const,
    actorId: 'actor',
    roomId: 'room',
    threadId: 'thread',
    messageId: 'message',
  },
};

describe('chat projection', () => {
  it.each(['claude', 'codex', 'opencode', 'antigravity', 'cursor', 'kiro', 'junie'] as const)(
    'projects %s text with bounded full replacements and immediate final state',
    (provider) => {
      const projector = new ChatProjector(session(provider), null, null);
      projector.bindTurn('turn', context);
      const base = {
        provider,
        sessionId: 'session',
        eventId: 'native-event',
        createdAt: '2026-09-07T12:00:00Z',
        turnId: 'turn',
      };
      const first = projector.ingest(
        {
          ...base,
          type: 'item.started',
          item: {
            id: 'answer',
            type: 'assistant_message',
            status: 'in_progress',
            title: '',
            text: '',
          },
        },
        0
      );
      expect(first).toHaveLength(1);
      expect(
        projector.ingest({ ...base, type: 'content.delta', itemId: 'answer', delta: 'Hello' }, 10)
      ).toEqual([]);
      const update = projector.ingest(
        { ...base, type: 'content.delta', itemId: 'answer', delta: ' world' },
        250
      )[0];
      expect(update).toMatchObject({
        type: 'item.upsert',
        item: {
          text: 'Hello world',
          revision: 2,
          origin: null,
        },
      });
      expect(
        projector.ingest(
          {
            ...base,
            type: 'item.completed',
            item: {
              id: 'answer',
              type: 'assistant_message',
              status: 'completed',
              title: '',
              text: 'Hello world!',
            },
          },
          260
        )[0]
      ).toMatchObject({ item: { revision: 3, status: 'completed', text: 'Hello world!' } });
    }
  );
  it('excludes reasoning and tool payload/output while preserving verified user origin', () => {
    const projector = new ChatProjector(session('claude'), null, null);
    projector.bindTurn('turn', context);
    const base = {
      provider: 'claude',
      sessionId: 'session',
      eventId: 'native-event',
      createdAt: '2026-09-07T12:00:00Z',
      turnId: 'turn',
    };
    expect(
      projector.ingest(
        {
          ...base,
          type: 'item.started',
          item: {
            id: 'thought',
            type: 'reasoning',
            status: 'in_progress',
            title: 'Private',
            text: 'Private',
          },
        },
        0
      )
    ).toEqual([]);
    const output = projector.ingest(
      {
        ...base,
        type: 'item.completed',
        raw: { source: 'sdk', payload: { secret: 'private' } },
        item: {
          id: 'tool',
          type: 'command_execution',
          status: 'completed',
          title: 'Run tests',
          text: 'raw output',
          payload: { secret: 'private' },
        },
      },
      0
    );
    expect(JSON.stringify(output)).not.toMatch(/raw output|private|payload/);
    expect(
      projector.ingest(
        {
          ...base,
          type: 'item.completed',
          item: { id: 'user', type: 'user_message', status: 'completed', title: '', text: 'Hello' },
        },
        0
      )[0]
    ).toMatchObject({ item: { origin: context.origin } });
    expect(() =>
      projector.ingest(
        { ...base, sessionId: 'wrong', type: 'turn.started' } as ProviderRuntimeEvent,
        0
      )
    ).toThrow('identity');
  });
});

it('persists host sequences and acknowledgements across reloads', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'session-outbox-'));
  try {
    const path = join(dir, 'events.jsonl');
    const outbox = await EventOutbox.load(path, 'session', 'epoch');
    const body = { type: 'session.upsert' as const, session: session('claude') };
    await Promise.all([
      outbox.append(body, '2026-09-07T12:00:00Z'),
      outbox.append(body, '2026-09-07T12:00:01Z'),
    ]);
    await expect(outbox.acknowledge(3)).rejects.toThrow('Invalid');
    await outbox.acknowledge(1);
    const recovered = await EventOutbox.load(path, 'session', 'epoch');
    expect(recovered.pending().map((x) => x.hostSequence)).toEqual([2]);
    expect((await recovered.append(body, '2026-09-07T12:00:02Z')).hostSequence).toBe(3);
    expect((await readFile(path, 'utf8')).split('\n').filter(Boolean)).toHaveLength(4);
    await expect(EventOutbox.load(path, 'other', 'epoch')).rejects.toThrow('identity');
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

it('preserves a long Unicode response in bounded wire items', () => {
  const projector = new ChatProjector(session('claude'), null, null);
  projector.bindTurn('turn', context);
  const text = '😀\n"'.repeat(20000);
  const events = projector.ingest(
    {
      provider: 'claude',
      sessionId: 'session',
      eventId: 'large',
      createdAt: '2026-09-07T12:00:00Z',
      turnId: 'turn',
      type: 'item.completed',
      item: { id: 'answer', type: 'assistant_message', status: 'completed', title: '', text },
    },
    0
  );
  expect(
    events.map((event) => (event.type === 'item.upsert' ? event.item.text : '')).join('')
  ).toBe(text);
  for (const event of events)
    expect(Buffer.byteLength(JSON.stringify(event))).toBeLessThan(60 * 1024);
});

describe('service tokens in streamed text', () => {
  const TOKEN = 'synthetic-installation-token-0123456789';
  const base = {
    provider: 'claude' as const,
    sessionId: 'session',
    eventId: 'native-event',
    createdAt: '2026-09-07T12:00:00Z',
    turnId: 'turn',
  };
  const texts = (bodies: ReturnType<ChatProjector['ingest']>) =>
    bodies.flatMap((body) => (body.type === 'item.upsert' ? [body.item.text] : []));

  function projector() {
    const redactions = new Redactions();
    redactions.add(TOKEN);
    const projected = new ChatProjector(session('claude'), redactions, null);
    projected.bindTurn('turn', context);
    return projected;
  }

  it('never publishes part of a token that arrives over several chunks', () => {
    const p = projector();
    const published = texts(
      p.ingest(
        {
          ...base,
          type: 'item.started',
          item: {
            id: 'answer',
            type: 'assistant_message',
            status: 'in_progress',
            title: '',
            text: '',
          },
        },
        0
      )
    );
    const chunks = [
      'The token is ',
      TOKEN.slice(0, 12),
      TOKEN.slice(12, 25),
      TOKEN.slice(25),
      ' ok',
    ];
    chunks.forEach((delta, index) =>
      published.push(
        ...texts(
          p.ingest({ ...base, type: 'content.delta', itemId: 'answer', delta }, (index + 1) * 300)
        )
      )
    );
    published.push(...texts(p.flush(10_000, true)));
    expect(published.at(-1)).toBe('The token is [REDACTED] ok');
    for (const text of published) expect(text).not.toContain(TOKEN.slice(0, 8));
  });

  it('scrubs a token before a long message is split into parts', () => {
    const p = projector();
    const text = `${'a'.repeat(4096 - 10)}${TOKEN} done`;
    const parts = texts(
      p.ingest(
        {
          ...base,
          type: 'item.completed',
          item: { id: 'answer', type: 'assistant_message', status: 'completed', title: '', text },
        },
        0
      )
    );
    expect(parts.join('')).toBe(`${'a'.repeat(4096 - 10)}[REDACTED] done`);
    for (const part of parts) expect(part).not.toContain(TOKEN.slice(-8));
  });
});

describe('tool details', () => {
  const key = `sk-${'q'.repeat(24)}`;
  const base = {
    provider: 'claude',
    sessionId: 'session',
    eventId: 'native-event',
    createdAt: '2026-09-07T12:00:00Z',
    turnId: 'turn',
  } as const;
  const detail: ToolDetailParts = {
    type: 'command_execution',
    input: { command: `echo ${key}` },
    head: 'done',
    tail: '',
    outputClipped: false,
    exitCode: null,
  };
  const tool = (status: 'in_progress' | 'completed'): ProviderRuntimeEvent => ({
    ...base,
    type: status === 'completed' ? 'item.completed' : 'item.started',
    item: { id: 'tool', type: 'command_execution', status, title: 'Ran echo' },
  });
  const textOf = (bodies: ReturnType<ChatProjector['ingest']>) =>
    bodies.flatMap((body) => (body.type === 'item.upsert' ? [body.item.text] : []));

  it('publishes a tool call as its title alone unless the agent opted in', () => {
    const projector = new ChatProjector(session('claude'), null, null);
    projector.bindTurn('turn', context);
    expect(textOf(projector.ingest(tool('completed'), 0))).toEqual(['']);
  });

  it('publishes redacted input and output once opted in, and follows streamed output', () => {
    let current: ToolDetailParts = { ...detail, head: '' };
    const projector = new ChatProjector(session('claude'), new Redactions(), () => current);
    projector.bindTurn('turn', context);
    expect(textOf(projector.ingest(tool('in_progress'), 0))).toEqual(['Input: $ echo [REDACTED]']);
    current = { ...detail, head: 'done\n' };
    expect(
      textOf(projector.ingest({ ...base, type: 'item.delta', itemId: 'tool', delta: 'done' }, 300))
    ).toEqual(['Input: $ echo [REDACTED]\nOutput:\ndone']);
  });
});

describe('subagent projection', () => {
  function child(
    id: string,
    status: 'in_progress' | 'completed' | 'failed',
    at: number,
    nativeChildId = id
  ): ProviderRuntimeEvent {
    return {
      provider: 'claude',
      sessionId: 'session',
      turnId: 'turn',
      eventId: `event-${id}-${at}`,
      createdAt: new Date(at).toISOString(),
      type: status === 'in_progress' ? 'item.updated' : 'item.completed',
      item: {
        id,
        type: 'subagent',
        status,
        title: 'Review changes',
        toolName: 'Reviewer',
        nativeChildId,
        text: 'Private child transcript',
        payload: { private: 'raw payload' },
      },
    };
  }

  it('keeps child identity, hides output, coalesces updates and ignores stale starts', () => {
    const projector = new ChatProjector(session('claude'), null);
    projector.bindTurn('turn', context);
    const first = projector.ingest(child('spawn', 'in_progress', 1000, 'child-a'), 0);
    expect(first).toMatchObject([
      {
        type: 'item.upsert',
        item: {
          itemId: '["turn","subagent","child-a"]',
          kind: 'tool-activity',
          subagent: true,
          title: 'Reviewer: Review changes',
          text: '',
          status: 'in-progress',
          revision: 1,
        },
      },
    ]);
    expect(JSON.stringify(first)).not.toContain('Private');
    expect(JSON.stringify(first)).not.toContain('raw payload');
    const done = projector.ingest(child('finish', 'completed', 2000, 'child-a'), 1);
    expect(done).toMatchObject([
      { item: { itemId: '["turn","subagent","child-a"]', revision: 2, status: 'completed' } },
    ]);
    expect(projector.ingest(child('spawn', 'in_progress', 1000, 'child-a'), 1000)).toEqual([]);
    expect(projector.ingest(child('finish', 'completed', 2000, 'child-a'), 1000)).toEqual([]);
    expect(projector.ingest(child('another', 'in_progress', 3000), 1000)).toHaveLength(1);
  });

  it('restores revisions after replay and keeps sibling failures independent', () => {
    const projector = new ChatProjector(session('claude'), null);
    projector.bindTurn('turn', context);
    const first = projector.ingest(child('a', 'in_progress', 1000), 0);
    const recovered = new ChatProjector(session('claude'), null);
    recovered.restore(first.flatMap((body) => (body.type === 'item.upsert' ? [body.item] : [])));
    recovered.bindTurn('turn', context);
    expect(recovered.ingest(child('a', 'failed', 2000), 0)).toMatchObject([
      { item: { revision: 2, status: 'failed' } },
    ]);
    expect(recovered.ingest(child('b', 'in_progress', 2000), 0)).toMatchObject([
      { item: { revision: 1, status: 'in-progress' } },
    ]);
  });

  it('coalesces rapid child description changes and flushes the latest revision', () => {
    const projector = new ChatProjector(session('claude'), null);
    projector.bindTurn('turn', context);
    projector.ingest(child('a', 'in_progress', 1000), 0);
    const update = child('a', 'in_progress', 1100);
    if (update.type !== 'item.updated') throw new Error('Expected child update');
    update.item.title = 'Checking tests';
    expect(projector.ingest(update, 10)).toEqual([]);
    update.item.title = 'Checking formatting';
    expect(projector.ingest(update, 20)).toEqual([]);
    expect(projector.flush(250, false)).toMatchObject([
      { item: { title: 'Reviewer: Checking formatting', revision: 2 } },
    ]);
    expect(projector.flush(500, false)).toEqual([]);
  });

  it('redacts child descriptions before they enter the shared journal', () => {
    const redactions = new Redactions();
    redactions.add('demo-private-value');
    const projector = new ChatProjector(session('claude'), redactions);
    projector.bindTurn('turn', context);
    const event = child('a', 'in_progress', 1000);
    if (event.type !== 'item.updated') throw new Error('Expected child update');
    event.item.title = 'Inspect demo-private-value';
    expect(JSON.stringify(projector.ingest(event, 0))).not.toContain('demo-private-value');
  });
});

describe('status line fields', () => {
  const redactionsOf = (token: string) => {
    const redactions = new Redactions();
    redactions.add(token);
    return redactions;
  };
  const base = {
    provider: 'claude' as const,
    sessionId: 'session',
    eventId: 'native-event',
    createdAt: '2026-09-07T12:00:00Z',
    turnId: 'turn',
  };

  it("carries a tool call's description in the agent's own words, and never the payload", () => {
    const projector = new ChatProjector(session('claude'), null);
    projector.bindTurn('turn', context);
    const [published] = projector.ingest(
      {
        ...base,
        type: 'item.started',
        item: {
          id: 'call',
          type: 'command_execution',
          status: 'in_progress',
          title: 'npm test -- --run',
          toolName: 'Bash',
          payload: { command: 'npm test -- --run', description: 'Run the unit tests' },
          description: 'Run the unit tests',
        },
      },
      0
    );
    expect(published).toMatchObject({
      type: 'item.upsert',
      item: { title: 'npm test -- --run', description: 'Run the unit tests' },
    });
    expect(JSON.stringify(published)).not.toContain('payload');
  });

  it('leaves the description out of a call the agent did not describe', () => {
    const projector = new ChatProjector(session('claude'), null);
    projector.bindTurn('turn', context);
    const [published] = projector.ingest(
      {
        ...base,
        type: 'item.started',
        item: { id: 'call', type: 'tool_call', status: 'in_progress', title: 'Read a.ts' },
      },
      0
    );
    expect(published).toMatchObject({ type: 'item.upsert' });
    expect(published.type === 'item.upsert' && 'description' in published.item).toBe(false);
  });

  it('carries the raw name of the tool a call invoked, and leaves it out where there is none', () => {
    const projector = new ChatProjector(session('claude'), null);
    projector.bindTurn('turn', context);
    const [published] = projector.ingest(
      {
        ...base,
        type: 'item.started',
        item: {
          id: 'call',
          type: 'subagent',
          status: 'in_progress',
          title: 'Review the diff',
          toolName: 'reviewer',
          tool: 'Task',
        },
      },
      0
    );
    expect(published).toMatchObject({ type: 'item.upsert', item: { tool: 'Task' } });
    const [plain] = projector.ingest(
      {
        ...base,
        type: 'item.started',
        item: { id: 'call-2', type: 'tool_call', status: 'in_progress', title: 'Read a.ts' },
      },
      0
    );
    expect(plain).toMatchObject({ type: 'item.upsert' });
    expect(plain!.type === 'item.upsert' && 'tool' in plain!.item).toBe(false);
  });

  it('redacts a description before it enters the shared journal', () => {
    const projector = new ChatProjector(session('claude'), redactionsOf('secret-token-123'));
    projector.bindTurn('turn', context);
    const [published] = projector.ingest(
      {
        ...base,
        type: 'item.started',
        item: {
          id: 'call',
          type: 'command_execution',
          status: 'in_progress',
          title: 'curl',
          description: 'Call the API with secret-token-123',
        },
      },
      0
    );
    expect(JSON.stringify(published)).not.toContain('secret-token-123');
  });

  it("publishes a running turn's token count at most every two seconds, and the last one at its end", () => {
    const projector = new ChatProjector(session('claude'), null);
    projector.bindTurn('turn', context);
    const progress = (outputTokens: number, now: number) =>
      projector.ingest({ ...base, type: 'turn.progress', outputTokens }, now);

    expect(progress(10, 0)).toEqual([
      {
        type: 'turn.upsert',
        turnId: 'turn',
        status: 'running',
        commandId: 'command',
        outputTokens: 10,
      },
    ]);
    expect(progress(40, 500)).toEqual([]);
    expect(progress(40, 900)).toEqual([]);
    expect(projector.flush(1900, false)).toEqual([]);
    expect(projector.flush(2000, false)).toEqual([
      {
        type: 'turn.upsert',
        turnId: 'turn',
        status: 'running',
        commandId: 'command',
        outputTokens: 40,
      },
    ]);
    expect(projector.flush(5000, false)).toEqual([]);
    expect(progress(90, 5100)).toHaveLength(1);
    progress(120, 5200);
    expect(
      projector.ingest({ ...base, type: 'turn.completed', outcome: 'completed', usage: [] }, 5300)
    ).toEqual([
      {
        type: 'turn.upsert',
        turnId: 'turn',
        status: 'completed',
        commandId: 'command',
        outputTokens: 120,
      },
    ]);
    expect(projector.flush(9000, false)).toEqual([]);
  });

  it('shows background work on the latest turn, past its end, until a new turn takes it', () => {
    const projector = new ChatProjector(session('claude'), null);
    projector.bindTurn('turn', context);
    projector.bindTurn('next', context);
    const task = { taskId: 'task-1', description: 'Watch the build', kind: 'shell' as const };
    projector.ingest({ ...base, type: 'turn.started' }, 0);
    projector.ingest({ ...base, type: 'turn.completed', outcome: 'completed', usage: [] }, 10);
    expect(projector.ingest({ ...base, type: 'session.background', tasks: [task] }, 20)).toEqual([
      {
        type: 'turn.upsert',
        turnId: 'turn',
        status: 'completed',
        commandId: 'command',
        background: [task],
      },
    ]);
    expect(projector.ingest({ ...base, turnId: 'next', type: 'turn.started' }, 30)).toEqual([
      {
        type: 'turn.upsert',
        turnId: 'turn',
        status: 'completed',
        commandId: 'command',
        background: [],
      },
      {
        type: 'turn.upsert',
        turnId: 'next',
        status: 'running',
        commandId: 'command',
        background: [task],
      },
    ]);
    expect(projector.ingest({ ...base, type: 'session.background', tasks: [] }, 40)).toEqual([
      {
        type: 'turn.upsert',
        turnId: 'next',
        status: 'running',
        commandId: 'command',
        background: [],
      },
    ]);
    expect(
      projector.ingest({ ...base, turnId: 'next', type: 'turn.progress', outputTokens: 5 }, 50)
    ).toEqual([
      {
        type: 'turn.upsert',
        turnId: 'next',
        status: 'running',
        commandId: 'command',
        outputTokens: 5,
      },
    ]);
  });

  it('says nothing about tokens for a provider that does not count them', () => {
    const projector = new ChatProjector(session('codex'), null);
    projector.bindTurn('turn', context);
    expect(
      projector.ingest(
        { ...base, provider: 'codex', type: 'turn.completed', outcome: 'completed', usage: [] },
        0
      )
    ).toEqual([{ type: 'turn.upsert', turnId: 'turn', status: 'completed', commandId: 'command' }]);
  });
});
