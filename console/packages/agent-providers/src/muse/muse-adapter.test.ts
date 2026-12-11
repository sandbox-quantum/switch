import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ProviderConversationUnavailableError,
  SteerNotSentError,
  type ProviderSessionStartInput,
} from '../adapter';
import { FakeAppServer } from '../codex/fake-app-server';
import type { ProviderRuntimeEvent } from '../events';
import { createMuseAdapter } from './muse-adapter';

const servers: FakeAppServer[] = [];
const spawnArgs: string[][] = [];

let nextServerSetup: ((server: FakeAppServer) => void) | null = null;

vi.mock('../provider-process', () => ({
  spawnProvider: (_command: string, args: string[]) => {
    spawnArgs.push(args);
    const server = new FakeAppServer();
    servers.push(server);
    if (nextServerSetup) {
      const setup = nextServerSetup;
      nextServerSetup = null;
      setup(server);
    } else {
      wireDefaultHandshake(server);
    }
    return server;
  },
  stopProvider: (child: FakeAppServer) => {
    child.kill('SIGTERM');
  },
}));

function baseStartInput(
  overrides: Partial<ProviderSessionStartInput> = {}
): ProviderSessionStartInput {
  return {
    sessionId: 'sess-1',
    cwd: '/tmp/work',
    runtimeMode: 'approval-required',
    env: { PATH: '/usr/bin', HOME: '/tmp/home' },
    mcpServers: {},
    connectorMcpServers: [],
    ...overrides,
  };
}

function wireDefaultHandshake(server: FakeAppServer, nativeSessionId = 'muse-sess-1'): void {
  server.reply('initialize', {
    experimentalApi: false,
    grantedCapabilities: ['sessionMcp'],
    museHome: '/tmp/muse-home',
    serverInfo: { name: 'muse', version: '1.4.28' },
  });
  server.reply('session/start', {
    session: {
      sessionId: nativeSessionId,
      activeTurnId: null,
      modelId: 'muse-spark-1.3',
      providerId: 'meta',
      status: 'idle',
      workspaceRoot: '/tmp/work',
    },
    viewCursor: 'v13:1',
  });
}

describe('MuseAdapter', () => {
  beforeEach(() => {
    servers.length = 0;
    spawnArgs.length = 0;
    nextServerSetup = null;
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('starts a session, passes runtimeMode flags, streams a turn and ignores internal items', async () => {
    const adapter = createMuseAdapter({ binaryPath: '/usr/local/bin/muse' });
    const events: ProviderRuntimeEvent[] = [];
    adapter.subscribe((e) => events.push(e));

    const session = await adapter.startSession(
      baseStartInput({
        systemContext: 'Follow Switch conventions.',
        mcpServers: {
          switch: { transport: 'stdio', command: 'node', args: ['mcp.js'] },
          remote: { transport: 'http', url: 'https://example.test/mcp' },
        },
      })
    );
    const server = servers[0]!;

    expect(session.nativeSessionId).toBe('muse-sess-1');
    expect(spawnArgs[0]).toEqual(['serve', '--trust-workspace']);

    const startReq = server.received.find((m) => m.method === 'session/start');
    expect(startReq?.params).toMatchObject({
      workspaceRoot: '/tmp/work',
      approvalMode: 'onRequest',
      permissionProfile: ':ask-me',
      config: {
        developerPrompt: 'Follow Switch conventions.',
        mcpServers: {
          switch: { transport: 'stdio', command: 'node', args: ['mcp.js'], mode: 'required' },
          remote: {
            transport: 'streamableHttp',
            url: 'https://example.test/mcp',
            mode: 'required',
          },
        },
      },
    });

    server.reply('turn/start', {
      commandId: 'cmd-1',
      disposition: 'started',
      startedNewTurn: true,
      status: 'accepted',
      turnId: 'native-turn-1',
    });

    const turnResult = await adapter.sendTurn({
      sessionId: 'sess-1',
      turnId: 'caller-turn-1',
      text: 'Hello Muse',
    });
    expect(turnResult).toEqual({ turnId: 'caller-turn-1' });

    server.notify('turn/started', {
      sessionId: 'muse-sess-1',
      turnId: 'native-turn-1',
      commandId: 'cmd-1',
    });
    server.notify('item/started', {
      sessionId: 'muse-sess-1',
      item: {
        itemId: 'item-msg-1',
        kind: 'agentMessage',
        status: 'inProgress',
        revision: 1,
        turnId: 'native-turn-1',
        text: '',
      },
    });
    server.notify('item/delta', {
      sessionId: 'muse-sess-1',
      itemId: 'item-msg-1',
      delta: 'Hi there!',
      field: 'text',
    });
    server.notify('item/completed', {
      sessionId: 'muse-sess-1',
      item: {
        itemId: 'item-msg-1',
        kind: 'agentMessage',
        status: 'completed',
        revision: 2,
        turnId: 'native-turn-1',
        text: 'Hi there!',
      },
    });
    // Internal reminderChild should be ignored
    server.notify('item/started', {
      sessionId: 'muse-sess-1',
      item: {
        itemId: 'item-rem-1',
        kind: 'reminderChild',
        status: 'inProgress',
        revision: 1,
        turnId: 'native-turn-1',
      },
    });
    server.notify('session/tokenUsage', {
      sessionId: 'muse-sess-1',
      turnId: 'native-turn-1',
      modelId: 'muse-spark-1.3',
      promptTokens: 100,
      totalTokens: 120,
      usage: { inputTokens: 100, outputTokens: 20, cachedTokens: 10, reasoningTokens: 0 },
    });
    server.notify('turn/completed', {
      sessionId: 'muse-sess-1',
      turnId: 'native-turn-1',
      terminal: 'completed',
    });

    expect(events.some((e) => e.type === 'content.delta' && e.delta === 'Hi there!')).toBe(true);
    expect(events.some((e) => e.type === 'item.started' && e.item.id === 'item-rem-1')).toBe(false);
    const completed = events.find((e) => e.type === 'turn.completed');
    expect(completed).toMatchObject({
      type: 'turn.completed',
      turnId: 'caller-turn-1',
      outcome: 'completed',
      usage: [
        {
          model: 'muse-spark-1.3',
          inputTokens: 100,
          outputTokens: 20,
          cacheReadTokens: 10,
          cacheWriteTokens: 0,
        },
      ],
    });

    await adapter.stopAll();
  });

  it('handles approval requests, omits localPersistent choices, and sends approval/decide', async () => {
    const adapter = createMuseAdapter();
    const events: ProviderRuntimeEvent[] = [];
    adapter.subscribe((e) => events.push(e));

    await adapter.startSession(baseStartInput());
    const server = servers[0]!;

    server.reply('approval/decide', { status: 'accepted' });
    server.send({
      id: 99,
      method: 'approval/request',
      params: {
        approvalId: 'appr-1',
        sessionId: 'muse-sess-1',
        turnId: 'native-turn-1',
        itemId: 'tool-1',
        toolCallId: 'call-1',
        toolName: 'bash',
        rawArgs: '{"command":"rm -rf tmp"}',
        subject: { kind: 'shell', command: 'rm -rf tmp' },
        availableChoices: [
          { choiceId: 'c-once', decision: 'approved', label: 'Allow once', scope: 'once' },
          {
            choiceId: 'c-session',
            decision: 'approvedForSession',
            label: 'Allow for session',
            scope: 'session',
          },
          {
            choiceId: 'c-persist',
            decision: 'approvedPolicyAmendment',
            label: 'Always allow',
            scope: 'localPersistent',
          },
          { choiceId: 'c-deny', decision: 'denied', label: 'Deny', scope: 'once' },
        ],
        currentRequirementId: { kind: 'shell', sourceIndex: 0 },
      },
    });

    await new Promise((r) => setTimeout(r, 20));
    // Must acknowledge the server-initiated request with an empty receipt
    expect(server.received.find((m) => m.id === 99 && m.result !== undefined)).toBeTruthy();

    const opened = events.find((e) => e.type === 'request.opened');
    expect(opened).toMatchObject({
      type: 'request.opened',
      requestId: 'appr-1',
      requestType: 'command_execution_approval',
      title: 'Run shell command',
      detail: 'rm -rf tmp',
      options: [
        { decision: 'accept', label: 'Allow once' },
        { decision: 'acceptForSession', label: 'Allow for session' },
        { decision: 'decline', label: 'Deny' },
      ],
    });

    await adapter.respondToRequest('sess-1', 'appr-1', 'accept');
    const decideReq = server.received.find((m) => m.method === 'approval/decide');
    expect(decideReq?.params).toMatchObject({
      sessionId: 'muse-sess-1',
      approvalId: 'appr-1',
      choiceId: 'c-once',
      requirementId: { kind: 'shell', sourceIndex: 0 },
    });

    await adapter.stopAll();
  });

  it('auto-approves non-connector Switch MCP tools without prompting', async () => {
    const adapter = createMuseAdapter();
    const events: ProviderRuntimeEvent[] = [];
    adapter.subscribe((e) => events.push(e));

    await adapter.startSession(
      baseStartInput({
        mcpServers: {
          switch_echo: { transport: 'stdio', command: 'node', args: ['echo.js'] },
        },
        connectorMcpServers: [],
      })
    );
    const server = servers[0]!;

    server.reply('approval/decide', { status: 'accepted' });
    server.send({
      id: 100,
      method: 'approval/request',
      params: {
        approvalId: 'appr-mcp',
        sessionId: 'muse-sess-1',
        turnId: 'native-turn-1',
        itemId: 'tool-mcp',
        toolCallId: 'call-mcp',
        toolName: 'mcp__switch_echo__ping',
        rawArgs: '{}',
        subject: { kind: 'tool', toolName: 'mcp__switch_echo__ping' },
        availableChoices: [
          { choiceId: 'allow-1', decision: 'approved', label: 'Allow', scope: 'once' },
          { choiceId: 'deny-1', decision: 'denied', label: 'Deny', scope: 'once' },
        ],
        currentRequirementId: { sourceIndex: 0 },
      },
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(events.some((e) => e.type === 'request.opened')).toBe(false);
    expect(server.received.find((m) => m.method === 'approval/decide')?.params).toMatchObject({
      approvalId: 'appr-mcp',
      choiceId: 'allow-1',
    });

    await adapter.stopAll();
  });

  it('handles userInput/request and sends userInput/answer', async () => {
    const adapter = createMuseAdapter();
    const events: ProviderRuntimeEvent[] = [];
    adapter.subscribe((e) => events.push(e));

    await adapter.startSession(baseStartInput());
    const server = servers[0]!;

    server.reply('userInput/answer', { status: 'accepted' });
    server.send({
      id: 101,
      method: 'userInput/request',
      params: {
        userInputId: 'ui-1',
        sessionId: 'muse-sess-1',
        turnId: 'native-turn-1',
        itemId: 'tool-ui',
        toolCallId: 'call-ui',
        toolName: 'request_user_input',
        questions: [
          {
            id: 'q1',
            header: 'Choice',
            question: 'Which approach?',
            options: [{ label: 'Option A' }, { label: 'Option B' }],
            selection: { mode: 'single' },
          },
        ],
      },
    });

    await new Promise((r) => setTimeout(r, 20));
    const req = events.find((e) => e.type === 'user-input.requested');
    expect(req).toMatchObject({
      type: 'user-input.requested',
      requestId: 'ui-1',
      questions: [
        {
          id: 'q1',
          header: 'Choice',
          question: 'Which approach?',
          multiSelect: false,
        },
      ],
    });

    await adapter.respondToUserInput('sess-1', 'ui-1', { q1: 'Option B' });
    expect(server.received.find((m) => m.method === 'userInput/answer')?.params).toMatchObject({
      sessionId: 'muse-sess-1',
      userInputId: 'ui-1',
      answers: [{ questionId: 'q1', selectedLabel: 'Option B' }],
    });

    await adapter.stopAll();
  });

  it('throws ProviderConversationUnavailableError when session/resume reports sessionNotFound', async () => {
    const adapter = createMuseAdapter();
    nextServerSetup = (server) => {
      server.reply('initialize', {
        experimentalApi: false,
        grantedCapabilities: ['sessionMcp'],
        museHome: '/tmp/muse-home',
        serverInfo: { name: 'muse', version: '1.4.28' },
      });
      server.on('message', (msg) => {
        if (msg.method === 'session/resume' && msg.id !== undefined) {
          server.send({
            id: msg.id,
            error: { code: -32011, message: 'session not found' },
          });
        }
      });
    };

    await expect(
      adapter.startSession(baseStartInput({ resume: { nativeSessionId: 'missing-id' } }))
    ).rejects.toBeInstanceOf(ProviderConversationUnavailableError);
  });

  it('throws SteerNotSentError when steering a turn that is no longer active', async () => {
    const adapter = createMuseAdapter();
    await adapter.startSession(baseStartInput());

    await expect(
      adapter.sendTurn({
        sessionId: 'sess-1',
        turnId: 't2',
        expectedTurnId: 't1',
        text: 'steer',
      })
    ).rejects.toBeInstanceOf(SteerNotSentError);

    await adapter.stopAll();
  });

  it('lists models with reasoning effort options and switches models', async () => {
    const adapter = createMuseAdapter();
    await adapter.startSession(baseStartInput());
    const server = servers[0]!;

    server.reply('model/list', {
      models: [
        {
          modelId: 'muse-spark-1.3',
          displayLabel: 'Muse Spark 1.3',
          description: 'Meta coding model',
          isDefault: true,
          isActive: true,
          providerId: 'meta',
          profileId: null,
          defaultReasoningEffort: 'high',
          variants: ['medium', 'high', 'max'],
        },
      ],
      providerId: 'meta',
      profileId: null,
    });

    const models = await adapter.listModels('sess-1');
    expect(models).toEqual([
      {
        id: 'muse-spark-1.3',
        label: 'Muse Spark 1.3',
        options: {
          effort: ['medium', 'high', 'max'],
        },
      },
    ]);

    server.reply('session/setModel', { status: 'accepted' });
    server.reply('session/setReasoningEffort', { status: 'accepted' });
    await adapter.setModel('sess-1', { id: 'muse-spark-1.2', options: { effort: 'max' } });
    expect(server.received.find((m) => m.method === 'session/setModel')?.params).toMatchObject({
      model: { modelId: 'muse-spark-1.2' },
    });
    expect(
      server.received.find((m) => m.method === 'session/setReasoningEffort')?.params
    ).toMatchObject({
      reasoningEffort: 'max',
    });

    await adapter.stopAll();
  });
});
