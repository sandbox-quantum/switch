import { randomUUID } from 'node:crypto';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Command, Session } from '@switch-console/shared/session-v1';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SteerNotSentError } from '../adapter';
import type { ProviderAdapter } from '../adapter';
import type { ProviderRuntimeEvent } from '../events';
import { abandonWaits, announcing, changed, until } from '../testing/until';
import { HostedSession, unreadSteeredNotice } from './session-host';

// The waits have no deadline of their own (see `until`), so this is the one
// clock: long enough for a slow disk, short enough that a host that never
// gets there still fails.
vi.setConfig({ testTimeout: 30_000 });

/** A host that tells `until` each time it calls its provider or publishes an event. */
async function startHost(
  ...[root, config, adapter]: Parameters<typeof HostedSession.start>
): Promise<HostedSession> {
  const host = await HostedSession.start(root, config, announcing(adapter));
  host.onPublished(changed);
  return host;
}

type SteerMode = 'steer' | 'refuse' | 'adopt' | 'unknown';

/**
 * A provider double whose turn stays open until the test completes it, so a
 * second message can be sent while the first turn is still running — the
 * moment steering exists for. In 'steer' mode a message for another turn is
 * folded into the open one, as Claude Code, Codex and OpenCode do; 'refuse'
 * throws, as a provider does when its running turn cannot take the message
 * after all; 'adopt' starts the message as a turn of its own right away, the
 * fallback Codex takes when a steer is refused.
 */
function setup(options: { steering: boolean; steerMode?: SteerMode }) {
  let listener: (event: ProviderRuntimeEvent) => void = () => {};
  let live = false;
  const emit = (event: Record<string, unknown>) =>
    listener({
      ...event,
      provider: 'claude',
      sessionId: 'session',
      eventId: randomUUID(),
      createdAt: new Date().toISOString(),
    } as ProviderRuntimeEvent);
  const sent: string[] = [];
  let openTurn: string | null = null;
  const steerMode = options.steerMode ?? 'steer';
  const adapter: ProviderAdapter = {
    provider: 'claude',
    capabilities: {
      resume: true,
      steering: options.steering,
      approvals: true,
      userInput: true,
      modelSwitchInSession: false,
    },
    startSession: vi.fn(async () => {
      live = true;
      emit({ type: 'session.state.changed', status: 'ready' });
      return { provider: 'claude' as const, sessionId: 'session', nativeSessionId: 'native' };
    }),
    sendTurn: vi.fn(async (input) => {
      sent.push(input.turnId);
      if (openTurn !== null && input.turnId !== openTurn) {
        if (steerMode === 'refuse')
          throw new SteerNotSentError('the running turn refused the message');
        if (steerMode === 'unknown') throw new Error('connection dropped');
        if (steerMode === 'adopt') return { turnId: input.turnId };
        return { turnId: input.turnId, steeredInto: openTurn };
      }
      openTurn = input.turnId;
      emit({ type: 'turn.started', turnId: input.turnId });
      return { turnId: input.turnId };
    }),
    interruptTurn: vi.fn(async () => {}),
    respondToRequest: vi.fn(async () => {}),
    respondToUserInput: vi.fn(async () => {}),
    stopSession: vi.fn(async () => {
      live = false;
      emit({ type: 'session.exited', reason: 'Stopped' });
    }),
    stopAll: vi.fn(async () => {}),
    hasSession: () => live,
    subscribe: (fn) => {
      listener = fn;
      return () => {
        listener = () => {};
      };
    },
  };
  const config = {
    session: {
      sessionId: 'session',
      agentId: 'agent',
      hostId: 'host',
      epoch: 'epoch',
      provider: 'claude',
      status: 'starting',
      connectivity: 'online',
      pendingRequestIds: [],
      capabilities: {
        input: options.steering ? 'steer' : 'queue',
        approvals: true,
        questions: true,
        interrupt: true,
        reset: true,
        compact: false,
        modelChange: false,
        attachmentMimeTypes: [],
      },
    } as Session,
    input: {
      sessionId: 'session',
      cwd: tmpdir(),
      runtimeMode: 'approval-required' as const,
      env: {},
      mcpServers: {},
      connectorMcpServers: [],
    },
  };
  return {
    adapter,
    config,
    sent,
    emit,
    /** Ends the open turn the way a provider does when its work is done. */
    complete(turnId: string, outcome: 'completed' | 'error' = 'completed') {
      if (openTurn === turnId) openTurn = null;
      emit({ type: 'turn.completed', turnId, outcome, usage: [] });
    },
  };
}

function message(commandId: string, delivery: 'queue' | 'steer'): Command {
  return {
    contractVersion: 1,
    commandId,
    sessionId: 'session',
    epoch: 'epoch',
    origin: { actorId: 'user', surface: 'console', roomId: null, threadId: null, messageId: null },
    body: {
      type: 'message.send',
      delivery,
      text: `text of ${commandId}`,
      attachments: [],
    },
  };
}

function fromRoom(command: Command, roomId: string): Command {
  return { ...command, origin: { ...command.origin, surface: 'switch-web', roomId } };
}

describe('mid-turn steering', () => {
  const roots: string[] = [];
  const hosts: HostedSession[] = [];
  afterEach(async () => {
    try {
      for (const host of hosts.splice(0)) await host.shutdown();
      for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true });
    } finally {
      abandonWaits();
    }
  });

  async function start(
    options: { steering: boolean; steerMode?: SteerMode },
    extra: Partial<Parameters<typeof HostedSession.start>[1]> = {}
  ) {
    const root = await mkdtemp(join(tmpdir(), 'switch-steering-'));
    roots.push(root);
    const fixture = setup(options);
    const host = await startHost(root, { ...fixture.config, ...extra }, fixture.adapter);
    hosts.push(host);
    await until(() => expect(host.snapshot().session.status).toBe('ready'));
    return { ...fixture, root, host };
  }

  /** @property steering.capability-respected */
  it('steers a message sent mid-turn into the running turn', async () => {
    const { host, sent, complete } = await start({ steering: true });
    expect((await host.command(message('first', 'queue'))).status).toBe('applied');
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));

    const steered = await host.command(message('correction', 'steer'));

    expect(steered.status).toBe('applied');
    // The provider was handed the message while 'first' was still open, and
    // no second turn was ever published for it.
    expect(sent).toEqual(['first', 'correction']);
    expect(host.snapshot().turns.map((turn) => turn.turnId)).toEqual(['first']);
    const item = host.snapshot().items.find((entry) => entry.itemId === 'user-correction');
    expect(item?.turnId).toBe('first');
    expect(item?.delivery).toBe('steered');
    expect(item?.title).toBe('');

    complete('first');
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('completed'));
    // Finishing the turn does not send the steered message again as a turn.
    expect(sent).toEqual(['first', 'correction']);
    expect(host.snapshot().turns).toHaveLength(1);
  });

  it('tells the room when a turn stopped before reading a message steered into it', async () => {
    const { host, emit } = await start({ steering: true });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    await host.command(message('correction', 'steer'));

    emit({
      type: 'turn.completed',
      turnId: 'first',
      outcome: 'interrupted',
      usage: [],
      unreadSteered: 1,
    });

    await until(() =>
      expect(
        host.snapshot().notices.find((notice) => notice.code === 'STEERED_UNREAD')
      ).toMatchObject({
        level: 'warning',
        message:
          "1 message sent while I was working wasn't read before the turn stopped; send it again if it still matters.",
      })
    );
  });

  it('says nothing about steered messages when the provider read them', async () => {
    const { host, complete } = await start({ steering: true });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    await host.command(message('correction', 'steer'));
    complete('first');
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('completed'));
    expect(host.snapshot().notices.some((notice) => notice.code === 'STEERED_UNREAD')).toBe(false);
  });

  it('advertises steering from the provider, not from a config saved before it could', async () => {
    // A session first started before its provider could steer saved
    // `input: 'queue'` in its config, which its host reuses on every restart.
    const saved = setup({ steering: true }).config;
    const { host } = await start(
      { steering: true },
      {
        session: {
          ...saved.session,
          capabilities: { ...saved.session.capabilities, input: 'queue' },
        },
      }
    );
    expect(host.snapshot().session.capabilities.input).toBe('steer');

    const cannot = await start(
      { steering: false },
      {
        session: {
          ...saved.session,
          capabilities: { ...saved.session.capabilities, input: 'steer' },
        },
      }
    );
    expect(cannot.host.snapshot().session.capabilities.input).toBe('queue');
  });

  /** @property steering.turn-end-race-no-loss */
  it('runs a steered message as the next turn when no turn is running', async () => {
    const { host, sent } = await start({ steering: true });

    const sentCommand = await host.command(message('only', 'steer'));

    expect(sentCommand.status).toBe('applied');
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    expect(host.snapshot().turns[0]?.turnId).toBe('only');
    expect(sent).toEqual(['only']);
    const item = host.snapshot().items.find((entry) => entry.itemId === 'user-only');
    expect(item?.turnId).toBe('only');
    expect(item?.title).toBe('');
    expect(item?.delivery).toBeUndefined();
  });

  it('queues the message when the provider refuses the steer', async () => {
    const { host, sent, complete } = await start({ steering: true, steerMode: 'refuse' });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));

    const refused = await host.command(message('correction', 'steer'));

    expect(refused.status).toBe('applied');
    expect(host.snapshot().notices.some((notice) => notice.code === 'STEERING_FALLBACK')).toBe(
      true
    );
    // The message waits as a queued turn of its own, delivered exactly once:
    // the refused attempt and the queued turn's start are its two sends.
    expect(host.snapshot().turns.find((turn) => turn.turnId === 'correction')?.status).toBe(
      'queued'
    );
    complete('first');
    await until(() =>
      expect(host.snapshot().turns.find((turn) => turn.turnId === 'correction')?.status).toBe(
        'running'
      )
    );
    expect(sent).toEqual(['first', 'correction', 'correction']);
  });

  it('does not resend a steer whose provider outcome is unknown', async () => {
    const { host, sent, complete } = await start({ steering: true, steerMode: 'unknown' });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    const result = await host.command(message('correction', 'steer'));
    expect(result.status).toBe('unknown');
    expect(host.snapshot().turns.find((turn) => turn.turnId === 'correction')).toBeUndefined();
    // Still shown, in the turn it was meant for, rather than vanishing.
    const item = host.snapshot().items.find((entry) => entry.itemId === 'user-correction');
    expect(item?.turnId).toBe('first');
    expect(item?.title).toBe('Sent to the running turn; the agent may not have received it');
    expect(item?.delivery).toBeUndefined();
    expect(host.snapshot().session.status).not.toBe('error');
    complete('first');
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('completed'));
    expect(sent).toEqual(['first', 'correction']);
  });

  it('never resends a message the provider ran outside the turn it was meant for', async () => {
    const { host, sent, complete } = await start({ steering: true, steerMode: 'adopt' });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));

    const result = await host.command(message('correction', 'steer'));

    expect(result.status).toBe('unknown');
    const item = host.snapshot().items.find((entry) => entry.itemId === 'user-correction');
    expect(item?.turnId).toBe('first');
    expect(item?.title).toBe('Sent to the running turn; the agent may not have received it');
    expect(item?.delivery).toBeUndefined();
    complete('first');
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('completed'));
    expect(sent).toEqual(['first', 'correction']);
  });

  /** @property steering.capability-respected */
  it('refuses a steered message for a provider that cannot steer', async () => {
    const { host, sent } = await start({ steering: false });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));

    await expect(host.command(message('correction', 'steer'))).rejects.toThrow(
      'UNSUPPORTED_CAPABILITY: the selected provider cannot steer a running turn.'
    );
    expect(sent).toEqual(['first']);
    expect(host.snapshot().turns.map((turn) => turn.turnId)).toEqual(['first']);
  });

  /** @property steering.capability-respected */
  it('keeps queueing behind a running turn on a provider that cannot steer', async () => {
    const { host, sent, complete } = await start({ steering: false });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));

    const queued = await host.command(message('second', 'queue'));

    expect(queued.status).toBe('applied');
    expect(host.snapshot().turns.find((turn) => turn.turnId === 'second')?.status).toBe('queued');
    expect(sent).toEqual(['first']);
    complete('first');
    await until(() => expect(sent).toEqual(['first', 'second']));
    await until(() =>
      expect(host.snapshot().turns.find((turn) => turn.turnId === 'second')?.status).toBe('running')
    );
  });

  it('does not deliver a steered message again after a host restart', async () => {
    const { root, host, sent } = await start({ steering: true });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    await host.command(message('correction', 'steer'));
    expect(sent).toEqual(['first', 'correction']);
    await host.shutdown();
    hosts.splice(hosts.indexOf(host), 1);

    const next = setup({ steering: true });
    const recovered = await startHost(root, next.config, next.adapter);
    hosts.push(recovered);

    // The steered command was finished when the host stopped, so recovery
    // leaves it applied and never hands it to the provider again. The turn
    // it steered into was still running, so that turn reads interrupted.
    expect(next.sent).toEqual([]);
    expect(
      recovered.snapshot().commandStatuses.find((status) => status.commandId === 'correction')
        ?.status
    ).toBe('applied');
    expect(recovered.snapshot().turns[0]?.status).toBe('interrupted');
  });

  it('queues a steer for a turn not yet handed to the provider', async () => {
    let release: () => void = () => {};
    const staged = new Promise<void>((resolve) => {
      release = resolve;
    });
    const fixture = setup({ steering: true });
    const { host, sent, complete } = await start(
      { steering: true },
      {
        session: {
          ...fixture.config.session,
          capabilities: {
            ...fixture.config.session.capabilities,
            attachmentMimeTypes: ['text/plain'],
          },
        },
        stageAttachments: async (files) => {
          await staged;
          return files.map((file) => ({ ...file, path: `/tmp/${file.name}` })) as never;
        },
      }
    );
    const first = message('first', 'queue');
    if (first.body.type === 'message.send')
      first.body.attachments = [
        { attachmentId: 'a', name: 'notes.txt', mimeType: 'text/plain', bytes: 3 } as never,
      ];
    await host.command(first);
    // 'first' is the active turn but still staging its attachment.
    const early = await host.command(message('correction', 'steer'));
    expect(early.status).toBe('applied');
    expect(sent).toEqual([]);
    expect(host.snapshot().turns.find((turn) => turn.turnId === 'correction')?.status).toBe(
      'queued'
    );
    release();
    await until(() => expect(sent).toEqual(['first']));
    complete('first');
    await until(() => expect(sent).toEqual(['first', 'correction']));
  });

  it('does not report a refused steer as uncertain after a restart', async () => {
    const { root, host } = await start({ steering: true, steerMode: 'refuse' });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    await host.command(message('correction', 'steer'));
    await host.shutdown();
    hosts.splice(hosts.indexOf(host), 1);

    const next = setup({ steering: true });
    const recovered = await startHost(root, next.config, next.adapter);
    hosts.push(recovered);
    const notices = recovered.snapshot().notices.map((notice) => notice.message);
    expect(notices).toContain(
      'A queued turn was interrupted by the host restart and was not sent to the provider.'
    );
    expect(next.sent).toEqual([]);
  });

  it('runs a retried message as a turn of its own, never steered', async () => {
    const { host, sent, complete } = await start({ steering: true });
    const roomMessage = (commandId: string, messageId: string): Command => ({
      ...message(commandId, 'steer'),
      origin: {
        actorId: 'user',
        surface: 'switch-web',
        roomId: 'room',
        threadId: null,
        messageId,
      },
    });
    await host.command(roomMessage('failed', 'm1'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    complete('failed', 'error');
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('error'));
    await host.command(roomMessage('later', 'm2'));
    await until(() =>
      expect(host.snapshot().turns.find((turn) => turn.turnId === 'later')?.status).toBe('running')
    );

    await host.command({
      ...message('again', 'queue'),
      origin: {
        actorId: 'user',
        surface: 'switch-web',
        roomId: 'room',
        threadId: null,
        messageId: null,
      },
      body: { type: 'message.retry', messageId: 'm1' },
    });

    expect(sent).toEqual(['failed', 'later']);
    expect(host.snapshot().turns.find((turn) => turn.turnId === 'again')?.status).toBe('queued');
    complete('later');
    await until(() => expect(sent).toEqual(['failed', 'later', 'again']));
  });

  it('makes a turn offered to the agent owe a reply once an asked message steers into it', async () => {
    const replies: string[] = [];
    const { host, complete } = await start(
      { steering: true },
      {
        replyToRoom: async (reply) => {
          replies.push(reply.body);
        },
      }
    );
    const roomMessage = (commandId: string, messageId: string): Command => ({
      ...message(commandId, 'steer'),
      origin: {
        actorId: 'user',
        surface: 'switch-web',
        roomId: 'room',
        threadId: null,
        messageId,
      },
    });
    host.unaskedRoomTurn('first');
    await host.command(roomMessage('first', 'm1'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    await host.command(roomMessage('correction', 'm2'));

    complete('first');
    await until(() => expect(replies).toHaveLength(1));
  });

  it('keeps a turn offered to the agent free to stay silent when the steered message was offered too', async () => {
    const replies: string[] = [];
    const { host, complete } = await start(
      { steering: true },
      {
        replyToRoom: async (reply) => {
          replies.push(reply.body);
        },
      }
    );
    const roomMessage = (commandId: string, messageId: string): Command => ({
      ...message(commandId, 'steer'),
      origin: {
        actorId: 'user',
        surface: 'switch-web',
        roomId: 'room',
        threadId: null,
        messageId,
      },
    });
    host.unaskedRoomTurn('first');
    host.unaskedRoomTurn('correction');
    await host.command(roomMessage('first', 'm1'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    await host.command(roomMessage('correction', 'm2'));

    complete('first');
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('completed'));
    expect(replies).toEqual([]);
  });

  it('leaves an open approval for the person to answer when a message steers', async () => {
    const { host, emit } = await start({ steering: true });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    emit({
      type: 'request.opened',
      turnId: 'first',
      requestId: 'permission',
      requestType: 'tool_approval',
      title: 'Run rm -rf build',
      options: [{ decision: 'accept', label: 'Allow once' }],
    });
    await until(() => expect(host.snapshot().requests[0]?.state).toBe('open'));

    await host.command(message('correction', 'steer'));

    expect(host.snapshot().requests[0]?.state).toBe('open');
  });

  it('queues a message sent while the turn waits on an answer, and runs it after', async () => {
    const { host, emit, sent, complete } = await start({ steering: true });
    await host.command(message('first', 'queue'));
    await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
    emit({
      type: 'user-input.requested',
      turnId: 'first',
      requestId: 'confirm',
      questions: [
        {
          id: 'q1',
          header: 'Confirm',
          question: 'Create it?',
          options: [{ label: 'Create it', value: 'create' }],
          multiSelect: false,
          allowCustomAnswer: false,
        },
      ],
    });
    await until(() => expect(host.snapshot().requests[0]?.state).toBe('open'));

    await host.command(message('aside', 'steer'));
    expect(sent).toEqual(['first']);

    emit({ type: 'user-input.resolved', requestId: 'confirm' });
    complete('first');
    await until(() => expect(sent).toEqual(['first', 'aside']));
  });

  describe('a room message passed as context', () => {
    const origin = {
      surface: 'switch-web' as const,
      actorId: '@someone:test',
      roomId: 'room',
      threadId: null,
      messageId: '$said',
    };
    const offer = (host: HostedSession, contextId = 'context-1') =>
      host.offerContext({ contextId, text: 'what the room said', origin });

    it('joins the running turn, shown there without a delivery', async () => {
      const { host, sent, complete } = await start({ steering: true });
      await host.command(fromRoom(message('first', 'queue'), 'room'));
      await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));

      expect(await offer(host)).toBe(true);

      expect(sent).toEqual(['first', 'context-1']);
      const item = host.snapshot().items.find((entry) => entry.itemId === 'context-context-1');
      expect(item).toMatchObject({
        turnId: 'first',
        kind: 'user-message',
        text: 'what the room said',
        origin,
      });
      expect(item?.delivery).toBeUndefined();
      complete('first');
      await until(() => expect(host.snapshot().turns[0]?.status).toBe('completed'));
      expect(host.snapshot().turns).toHaveLength(1);
      expect(sent).toEqual(['first', 'context-1']);
    });

    it('is dropped from a turn another room asked for, or a private one', async () => {
      const elsewhere = await start({ steering: true });
      await elsewhere.host.command(fromRoom(message('first', 'queue'), 'another-room'));
      await until(() => expect(elsewhere.host.snapshot().turns[0]?.status).toBe('running'));
      expect(await offer(elsewhere.host)).toBe(false);
      expect(elsewhere.sent).toEqual(['first']);

      const own = await start({ steering: true });
      await own.host.command(message('first', 'queue'));
      await until(() => expect(own.host.snapshot().turns[0]?.status).toBe('running'));
      expect(await offer(own.host)).toBe(false);
      expect(own.sent).toEqual(['first']);
      expect(own.host.snapshot().items.some((item) => item.itemId.startsWith('context-'))).toBe(
        false
      );
    });

    it('is dropped when no turn is running or the provider cannot steer', async () => {
      const idle = await start({ steering: true });
      expect(await offer(idle.host)).toBe(false);
      expect(idle.sent).toEqual([]);

      const cannot = await start({ steering: false });
      await cannot.host.command(fromRoom(message('first', 'queue'), 'room'));
      await until(() => expect(cannot.host.snapshot().turns[0]?.status).toBe('running'));
      expect(await offer(cannot.host)).toBe(false);
      expect(cannot.sent).toEqual(['first']);
    });

    it('is dropped while the turn waits on an answer, which it would read as one', async () => {
      const { host, emit, sent } = await start({ steering: true });
      await host.command(fromRoom(message('first', 'queue'), 'room'));
      await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
      emit({
        type: 'user-input.requested',
        turnId: 'first',
        requestId: 'confirm',
        questions: [
          {
            id: 'q1',
            header: 'Confirm',
            question: 'Create it?',
            options: [{ label: 'Create it', value: 'create' }],
            multiSelect: false,
            allowCustomAnswer: false,
          },
        ],
      });
      await until(() => expect(host.snapshot().requests[0]?.state).toBe('open'));

      expect(await offer(host)).toBe(false);
      expect(sent).toEqual(['first']);
    });

    it('is dropped quietly when the turn refuses it, and said when nobody knows', async () => {
      const refused = await start({ steering: true, steerMode: 'refuse' });
      await refused.host.command(fromRoom(message('first', 'queue'), 'room'));
      await until(() => expect(refused.host.snapshot().turns[0]?.status).toBe('running'));
      expect(await offer(refused.host)).toBe(false);
      expect(refused.host.snapshot().notices).toEqual([]);
      expect(refused.host.snapshot().turns).toHaveLength(1);

      const unknown = await start({ steering: true, steerMode: 'unknown' });
      await unknown.host.command(fromRoom(message('first', 'queue'), 'room'));
      await until(() => expect(unknown.host.snapshot().turns[0]?.status).toBe('running'));
      expect(await offer(unknown.host)).toBe(false);
      expect(unknown.host.snapshot().notices.map((notice) => notice.code)).toEqual([
        'CONTEXT_UNKNOWN',
      ]);
      expect(unknown.host.snapshot().turns).toHaveLength(1);
    });

    it('is not counted among the unread messages a stopped turn asks to have sent again', async () => {
      const { host, emit } = await start({ steering: true });
      await host.command(fromRoom(message('first', 'queue'), 'room'));
      await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
      await host.command(fromRoom(message('correction', 'steer'), 'room'));
      expect(await offer(host)).toBe(true);

      // The provider reads oldest first: of two unread, one was sent by someone.
      emit({
        type: 'turn.completed',
        turnId: 'first',
        outcome: 'interrupted',
        usage: [],
        unreadSteered: 2,
      });

      await until(() =>
        expect(
          host.snapshot().notices.find((notice) => notice.code === 'STEERED_UNREAD')?.message
        ).toBe(unreadSteeredNotice(1))
      );
    });

    it('says nothing to send again when only context went unread', async () => {
      const { host, emit } = await start({ steering: true });
      await host.command(fromRoom(message('first', 'queue'), 'room'));
      await until(() => expect(host.snapshot().turns[0]?.status).toBe('running'));
      await host.command(fromRoom(message('correction', 'steer'), 'room'));
      expect(await offer(host)).toBe(true);

      emit({
        type: 'turn.completed',
        turnId: 'first',
        outcome: 'interrupted',
        usage: [],
        unreadSteered: 1,
      });

      await until(() => expect(host.snapshot().turns[0]?.status).toBe('interrupted'));
      expect(host.snapshot().notices.some((notice) => notice.code === 'STEERED_UNREAD')).toBe(
        false
      );
    });
  });
});
