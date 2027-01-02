import { randomUUID } from 'node:crypto';
import { mkdir, mkdtemp, realpath, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import type { ProviderSessionStartInput, RuntimeMode } from '../adapter';
import { ProviderConversationUnavailableError, ProviderSessionError } from '../adapter';
import { EventRecorder } from '../testing/event-recorder';
import { ClaudeAdapter, installShadowedWarningFilter } from './claude-adapter';
import type { FakeSdk } from './fake-sdk';
import { createFakeSdk } from './fake-sdk';

const SESSION = 'session-1';

function startInput(overrides: Partial<ProviderSessionStartInput> = {}): ProviderSessionStartInput {
  return {
    sessionId: SESSION,
    cwd: '/tmp/switch-claude',
    runtimeMode: 'approval-required',
    env: { PATH: '/usr/bin', HOME: '/home/agent' },
    mcpServers: {},
    connectorMcpServers: [],
    ...overrides,
  };
}

async function startSession(runtimeMode: RuntimeMode = 'approval-required') {
  const sdk = createFakeSdk();
  const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
  const recorder = new EventRecorder(adapter);
  const session = await adapter.startSession(startInput({ runtimeMode }));
  return { sdk, adapter, recorder, session };
}

function assistantMessage(id: string, content: Record<string, unknown>[]) {
  return {
    type: 'assistant',
    parent_tool_use_id: null,
    uuid: `assistant-${id}`,
    session_id: 'native-1',
    message: { id, role: 'assistant', content },
  };
}

function resultMessage(uuids: string[], overrides: Record<string, unknown> = {}) {
  return {
    type: 'result',
    subtype: 'success',
    is_error: false,
    user_message_uuid: uuids.at(-1),
    user_message_uuids: uuids,
    terminal_reason: 'completed',
    uuid: `result-${uuids.join('-')}`,
    session_id: 'native-1',
    ...overrides,
  };
}

describe('ClaudeAdapter session lifecycle', () => {
  it.each([undefined, { nativeSessionId: 'resumed-session' }])(
    'accepts the first message after initialization without a conversation init event: %j',
    async (resume) => {
      const sdk = createFakeSdk(false);
      const adapter = new ClaudeAdapter({
        query: sdk.query,
        claudeExecutablePath: '/bin/claude',
        savedConversationExists: async () => true,
      });
      const recorder = new EventRecorder(adapter);
      await adapter.startSession(startInput({ resume }));
      await recorder.waitFor('session.state.changed', (event) => event.status === 'ready', 1_000);
      await adapter.sendTurn({ sessionId: SESSION, turnId: 'first', text: 'Hello' });
      expect(await sdk.latest().waitForSent(1)).toHaveLength(1);
      expect(recorder.ofType('session.state.changed').at(-1)?.status).toBe('running');
      await adapter.stopAll();
    }
  );

  it('picks the CLI session id itself so a session is usable before init', async () => {
    const { sdk, adapter, recorder, session } = await startSession();
    expect(session.nativeSessionId).toMatch(/^[0-9a-f-]{36}$/);
    expect(session.provider).toBe('claude');
    expect(sdk.options().sessionId).toBe(session.nativeSessionId);
    const started = await recorder.waitFor('session.started', () => true, 1_000);
    expect(started.nativeSessionId).toBe(session.nativeSessionId);
    expect(adapter.hasSession(SESSION)).toBe(true);
    await recorder.waitFor('session.state.changed', (event) => event.status === 'ready', 1_000);
    expect(recorder.ofType('runtime.warning')).toHaveLength(0);
  });

  it('keeps a turn running when init arrives after input was sent', async () => {
    const { sdk, adapter, recorder, session } = await startSession();
    await recorder.waitFor('session.state.changed', (e) => e.status === 'ready', 1_000);
    await adapter.sendTurn({ sessionId: SESSION, turnId: 't1', text: 'work' });
    sdk.latest().emit({ type: 'system', subtype: 'init', session_id: session.nativeSessionId });
    sdk.latest().emit(assistantMessage('sync', [{ type: 'text', text: 'working' }]));
    await recorder.waitFor('item.completed', () => true, 1_000);
    expect(recorder.ofType('session.state.changed').at(-1)?.status).toBe('running');
  });

  it('shows a compaction Claude Code ran on its own inside a turn, with its sizes', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await recorder.waitFor('session.state.changed', (e) => e.status === 'ready', 1_000);
    await adapter.sendTurn({ sessionId: SESSION, turnId: 't1', text: 'work' });
    sdk.latest().emit({
      type: 'system',
      subtype: 'compact_boundary',
      compact_metadata: { trigger: 'auto', pre_tokens: 190000, post_tokens: 31000 },
    });
    const done = await recorder.waitFor(
      'item.completed',
      (event) => event.item.type === 'context_compaction',
      1_000
    );
    expect(done.turnId).toBe('t1');
    expect(done.item.compaction).toEqual({
      trigger: 'auto',
      tokensBefore: 190000,
      tokensAfter: 31000,
    });
  });

  it('warns when the CLI reports a different session id than the one requested', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    const recorder = new EventRecorder(adapter);
    await adapter.startSession(startInput());
    sdk.latest().emit({
      type: 'system',
      subtype: 'init',
      session_id: 'a-different-id',
      model: 'claude-sonnet-5',
      tools: [],
      mcp_servers: [],
    });
    const warning = await recorder.waitFor('runtime.warning', () => true, 1_000);
    expect(warning.message).toContain('a-different-id');
  });

  it('passes cwd, env, permission mode and MCP servers straight through', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    await adapter.startSession(
      startInput({
        runtimeMode: 'full-access',
        systemContext: 'Switch context',
        mcpServers: {
          switch_echo: { transport: 'stdio', command: 'node', args: ['server.mjs'] },
          remote: { transport: 'http', url: 'https://example.invalid/mcp' },
        },
      })
    );
    const options = sdk.options();
    expect(options.cwd).toBe('/tmp/switch-claude');
    expect(options.env).toEqual({ PATH: '/usr/bin', HOME: '/home/agent' });
    expect(options.permissionMode).toBe('bypassPermissions');
    expect(options.allowDangerouslySkipPermissions).toBe(true);
    expect(options.pathToClaudeCodeExecutable).toBe('/bin/claude');
    expect(options.includePartialMessages).toBe(true);
    expect(options.settingSources).toBeUndefined();
    expect(typeof options.canUseTool).toBe('function');
    expect(options.systemPrompt).toEqual({
      type: 'preset',
      preset: 'claude_code',
      snapshot: false,
      append: 'Switch context',
    });
    expect(options.mcpServers).toEqual({
      switch_echo: { type: 'stdio', command: 'node', args: ['server.mjs'] },
      remote: { type: 'http', url: 'https://example.invalid/mcp' },
    });
  });

  it('reaches the host’s Switch server over HTTP with its bearer, the connector plugin off', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    await adapter.startSession(
      startInput({
        mcpServers: {
          switch: {
            transport: 'http',
            url: 'http://127.0.0.1:4567/mcp',
            headers: { Authorization: 'Bearer per-session' },
          },
        },
      })
    );
    const options = sdk.options();
    expect(options.mcpServers).toEqual({
      switch: {
        type: 'http',
        url: 'http://127.0.0.1:4567/mcp',
        headers: { Authorization: '${SWITCH_MCP_SWITCH_AUTHORIZATION}' },
      },
    });
    expect(options.env).toEqual({
      PATH: '/usr/bin',
      HOME: '/home/agent',
      SWITCH_MCP_SWITCH_AUTHORIZATION: 'Bearer per-session',
    });
    expect(options.settings).toEqual({
      enabledPlugins: { 'switch-connector@switch-plugins': false },
      permissions: { allow: ['mcp__switch'] },
    });
  });

  it('resolves the variables a stdio server asks to forward into its env', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    await adapter.startSession(
      startInput({
        env: {
          PATH: '/usr/bin',
          HOME: '/home/agent',
          SWITCH_API_TOKEN: 'synthetic-switch-token',
        },
        mcpServers: {
          switch: {
            transport: 'stdio',
            command: 'npx',
            args: ['-y', 'runtime'],
            env: { HOME: '/explicit/home' },
            envVars: ['HOME', 'SWITCH_API_TOKEN', 'SWITCH_ABSENT'],
          },
        },
      })
    );
    expect(sdk.options().mcpServers).toEqual({
      switch: {
        type: 'stdio',
        command: 'npx',
        args: ['-y', 'runtime'],
        env: {
          HOME: '${SWITCH_MCP_SWITCH_HOME}',
          SWITCH_API_TOKEN: '${SWITCH_API_TOKEN}',
        },
      },
    });
    expect(sdk.options().env).toMatchObject({ SWITCH_MCP_SWITCH_HOME: '/explicit/home' });
  });

  it('disables only the duplicate Switch connector when the host supplies its server', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    await adapter.startSession(
      startInput({
        mcpServers: { switch: { transport: 'stdio', command: 'node', args: ['server.mjs'] } },
        connectorMcpServers: [],
      })
    );
    expect(sdk.options().settings).toEqual({
      enabledPlugins: { 'switch-connector@switch-plugins': false },
      permissions: { allow: ['mcp__switch'] },
    });
    expect(sdk.options().settingSources).toBeUndefined();
    const native = createFakeSdk();
    await new ClaudeAdapter({ query: native.query }).startSession(startInput());
    expect(native.options().settings).toBeUndefined();
  });

  it('excludes connector MCP servers from session settings allow permissions', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    await adapter.startSession(
      startInput({
        mcpServers: {
          switch: { transport: 'stdio', command: 'node', args: ['server.mjs'] },
          atlassian: { transport: 'http', url: 'http://127.0.0.1:4100/mcp' },
          other: { transport: 'stdio', command: 'node', args: ['other.mjs'] },
        },
        connectorMcpServers: ['atlassian'],
      })
    );
    expect(sdk.options().settings).toEqual({
      enabledPlugins: { 'switch-connector@switch-plugins': false },
      permissions: { allow: ['mcp__switch', 'mcp__other'] },
    });
  });

  it('runs as a named agent definition, and as none when the caller names none', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    await adapter.startSession(startInput({ agentName: 'e2e-claude-abc' }));
    expect(sdk.options().agent).toBe('e2e-claude-abc');

    const bare = createFakeSdk();
    const bareAdapter = new ClaudeAdapter({
      query: bare.query,
      claudeExecutablePath: '/bin/claude',
    });
    await bareAdapter.startSession(startInput());
    expect(bare.options().agent).toBeUndefined();
  });

  it('hands a definition over directly when the caller carries one', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    const definition = { description: 'Reviews diffs', prompt: 'Be careful.', model: 'opus' };
    await adapter.startSession(startInput({ agentName: 'reviewer', agentDefinition: definition }));
    expect(sdk.options().agent).toBe('reviewer');
    expect(sdk.options().agents).toEqual({ reviewer: definition });

    const named = createFakeSdk();
    await new ClaudeAdapter({
      query: named.query,
      claudeExecutablePath: '/bin/claude',
    }).startSession(startInput({ agentName: 'reviewer' }));
    expect(named.options().agents).toBeUndefined();
  });

  it('denies a command pattern as a permission rule, keeping the tool it names', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    const definition = {
      description: 'Reviews diffs',
      prompt: 'Be careful.',
      tools: ['Bash', 'Read', 'mcp__switch'],
      disallowedTools: ['Bash(curl:*)', 'Write', 'mcp__other'],
    };
    await adapter.startSession(startInput({ agentName: 'reviewer', agentDefinition: definition }));
    expect(sdk.options().agents).toEqual({
      reviewer: { ...definition, disallowedTools: ['Write', 'mcp__other'] },
    });
    expect(sdk.options().disallowedTools).toEqual(['Bash(curl:*)']);

    const onlyRules = createFakeSdk();
    await new ClaudeAdapter({
      query: onlyRules.query,
      claudeExecutablePath: '/bin/claude',
    }).startSession(
      startInput({
        agentName: 'reviewer',
        agentDefinition: {
          description: 'Reviews diffs',
          prompt: 'Be careful.',
          tools: ['Bash', 'Read'],
          disallowedTools: ['Bash(curl:*)', 'Read(./.env)'],
        },
      })
    );
    expect(onlyRules.options().agents?.reviewer).not.toHaveProperty('disallowedTools');
    expect(onlyRules.options().agents?.reviewer?.tools).toEqual(['Bash', 'Read']);
    expect(onlyRules.options().disallowedTools).toEqual(['Bash(curl:*)', 'Read(./.env)']);
  });

  it('leaves the session without deny rules when the definition names only tools', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    const definition = { description: 'd', prompt: 'p', disallowedTools: ['Write'] };
    await adapter.startSession(startInput({ agentName: 'reviewer', agentDefinition: definition }));
    expect(sdk.options().agents).toEqual({ reviewer: definition });
    expect(sdk.options().disallowedTools).toBeUndefined();
  });

  it('forwards the model and its reasoning effort, ignoring an effort it does not know', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    await adapter.startSession(
      startInput({ model: { id: 'claude-sonnet-5', options: { effort: 'high' } } })
    );
    expect(sdk.options().model).toBe('claude-sonnet-5');
    expect(sdk.options().effort).toBe('high');

    const odd = createFakeSdk();
    const oddAdapter = new ClaudeAdapter({ query: odd.query, claudeExecutablePath: '/bin/claude' });
    await oddAdapter.startSession(
      startInput({ model: { id: 'claude-sonnet-5', options: { effort: 'ludicrous' } } })
    );
    expect(odd.options().effort).toBeUndefined();
  });

  it('says so when it falls back to the CLI bundled with the SDK', async () => {
    const sdk = createFakeSdk();
    // No `claude` anywhere on this PATH, and no configured override.
    const adapter = new ClaudeAdapter({ query: sdk.query });
    const recorder = new EventRecorder(adapter);
    await adapter.startSession(startInput({ env: { PATH: '/nonexistent-switch-e2e' } }));
    expect(sdk.options().pathToClaudeCodeExecutable).toBeUndefined();
    const warning = await recorder.waitFor('runtime.warning', () => true, 1_000);
    expect(warning.message).toContain('bundled with the Agent SDK');
  });

  it('starts the SDK in the permission mode each runtime mode names', async () => {
    for (const [runtimeMode, permissionMode] of [
      ['approval-required', 'default'],
      ['auto-accept-edits', 'acceptEdits'],
      ['auto', 'auto'],
      ['full-access', 'bypassPermissions'],
    ] as const) {
      const sdk = createFakeSdk();
      const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
      await adapter.startSession(startInput({ runtimeMode }));
      expect(sdk.options().permissionMode).toBe(permissionMode);
    }
  });

  it('asks a person about what auto mode’s classifier leaves to the callback', async () => {
    const { sdk, adapter, recorder } = await startSession('auto');
    expect(sdk.options().allowDangerouslySkipPermissions).toBeUndefined();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const decision = sdk.canUseTool()(
      'Bash',
      { command: 'rm -rf build' },
      { signal: new AbortController().signal, toolUseID: 't1', requestId: 'control-t1' }
    );
    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    expect(opened.requestType).toBe('command_execution_approval');
    await adapter.respondToRequest(SESSION, opened.requestId, 'accept');
    expect(await decision).toMatchObject({ behavior: 'allow' });
  });

  it('never leaves approval-required to the person’s own default mode', async () => {
    // Unset, the CLI reads `defaultMode` from the person's settings; `auto`
    // there settles connector calls before the callback can ask.
    const { sdk } = await startSession('approval-required');
    expect(sdk.options()).toHaveProperty('permissionMode', 'default');
    expect(sdk.options().allowDangerouslySkipPermissions).toBeUndefined();
  });

  it('drops the SDK’s shadowed-callback warning and leaves other warnings alone', async () => {
    // The callback is registered under bypassPermissions on purpose — it is
    // what makes the CLI offer AskUserQuestion — so the SDK's warning about it
    // is filtered rather than obeyed.
    const seen: string[] = [];
    const collect = (warning: Error & { code?: string }) => seen.push(warning.code ?? '');
    process.on('warning', collect);
    const uninstall = installShadowedWarningFilter();
    try {
      process.emitWarning('shadowed', { code: 'CLAUDE_SDK_CAN_USE_TOOL_SHADOWED' });
      process.emitWarning('unrelated', { code: 'SOMETHING_ELSE' });
      await new Promise((resolve) => setTimeout(resolve, 10));
    } finally {
      uninstall();
      process.removeListener('warning', collect);
    }
    expect(seen).toEqual(['SOMETHING_ELSE']);
  });

  it('refuses to resume a conversation Claude never saved', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({
      query: sdk.query,
      claudeExecutablePath: '/bin/claude',
      savedConversationExists: async () => false,
    });
    await expect(
      adapter.startSession(startInput({ resume: { nativeSessionId: 'never-saved' } }))
    ).rejects.toBeInstanceOf(ProviderConversationUnavailableError);
  });

  it('resumes a native session instead of picking a new id', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({
      query: sdk.query,
      claudeExecutablePath: '/bin/claude',
      savedConversationExists: async (id) => id === 'earlier',
    });
    const session = await adapter.startSession(
      startInput({ resume: { nativeSessionId: 'earlier' } })
    );
    expect(sdk.options().resume).toBe('earlier');
    expect(sdk.options().sessionId).toBeUndefined();
    expect(session.nativeSessionId).toBe('earlier');
  });

  it('resumes a conversation under the model and instructions it is started with now', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({
      query: sdk.query,
      claudeExecutablePath: '/bin/claude',
      savedConversationExists: async (id) => id === 'earlier',
    });
    await adapter.startSession(
      startInput({
        resume: { nativeSessionId: 'earlier' },
        model: { id: 'claude-sonnet-4-6' },
        systemContext: 'Answer in one word.',
      })
    );
    expect(sdk.options()).toMatchObject({
      resume: 'earlier',
      model: 'claude-sonnet-4-6',
      // Not recorded, so a resumed conversation takes the instructions given now.
      systemPrompt: { append: 'Answer in one word.', snapshot: false },
    });
  });

  it('stops the session, closes the query and forgets it', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.stopSession(SESSION);
    const exited = await recorder.waitFor('session.exited', () => true, 1_000);
    expect(exited.reason).toBe('Session stopped.');
    expect(sdk.latest().closed).toBe(true);
    expect(adapter.hasSession(SESSION)).toBe(false);
    await expect(adapter.stopSession(SESSION)).rejects.toThrow(/Unknown session/);
  });
});

describe('ClaudeAdapter event translation', () => {
  it('streams assistant text as content deltas and closes the item', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'hi' });
    const query = sdk.latest();

    query.emit({
      type: 'stream_event',
      parent_tool_use_id: null,
      uuid: 'se-1',
      session_id: 'native-1',
      event: { type: 'message_start', message: { id: 'msg_1' } },
    });
    query.emit({
      type: 'stream_event',
      parent_tool_use_id: null,
      uuid: 'se-2',
      session_id: 'native-1',
      event: { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } },
    });
    for (const delta of ['Hello', ' world']) {
      query.emit({
        type: 'stream_event',
        parent_tool_use_id: null,
        uuid: `se-${delta}`,
        session_id: 'native-1',
        event: {
          type: 'content_block_delta',
          index: 0,
          delta: { type: 'text_delta', text: delta },
        },
      });
    }
    query.emit({
      type: 'stream_event',
      parent_tool_use_id: null,
      uuid: 'se-3',
      session_id: 'native-1',
      event: { type: 'content_block_stop', index: 0 },
    });
    query.emit(assistantMessage('msg_1', [{ type: 'text', text: 'Hello world' }]));

    const completed = await recorder.waitFor(
      'item.completed',
      (event) => event.item.type === 'assistant_message',
      1_000
    );
    expect(
      recorder.ofType('item.started').find((event) => event.item.id === 'msg_1#0')
    ).toMatchObject({ item: { type: 'assistant_message', status: 'in_progress', text: '' } });
    expect(completed.item.id).toBe('msg_1#0');
    expect(completed.item.text).toBe('Hello world');
    expect(recorder.assistantText('turn-1')).toBe('Hello world');
    expect(recorder.ofType('content.delta').map((event) => event.itemId)).toEqual([
      'msg_1#0',
      'msg_1#0',
    ]);
    expect(
      recorder.ofType('item.completed').filter((e) => e.item.type === 'assistant_message')
    ).toHaveLength(1);
  });

  it('counts the tokens a turn writes, estimated while a message streams and exact once it ends', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'hi' });
    const query = sdk.latest();
    const stream = (uuid: string, event: Record<string, unknown>, parent: string | null = null) =>
      query.emit({
        type: 'stream_event',
        parent_tool_use_id: parent,
        uuid,
        session_id: 'native-1',
        event,
      });

    stream('a', { type: 'message_start', message: { id: 'msg_1' } });
    stream('b', {
      type: 'content_block_start',
      index: 0,
      content_block: { type: 'text', text: '' },
    });
    stream('c', {
      type: 'content_block_delta',
      index: 0,
      delta: { type: 'text_delta', text: 'x'.repeat(40) },
    });
    stream('d', { type: 'message_delta', delta: {}, usage: { output_tokens: 12 } });
    stream('e', { type: 'message_start', message: { id: 'msg_2' } });
    stream('f', {
      type: 'content_block_delta',
      index: 0,
      delta: { type: 'input_json_delta', partial_json: 'y'.repeat(8) },
    });
    stream(
      'g',
      {
        type: 'content_block_delta',
        index: 0,
        delta: { type: 'text_delta', text: 'z'.repeat(400) },
      },
      'parent-tool'
    );

    await recorder.waitFor('turn.progress', (event) => event.outputTokens === 14, 1_000);
    expect(recorder.ofType('turn.progress').map((event) => event.outputTokens)).toEqual([
      10, 12, 14,
    ]);
    expect(recorder.ofType('turn.progress').every((event) => event.turnId === 'turn-1')).toBe(true);
  });

  it("carries the agent's own description of a command, and of no other tool", async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'hi' });
    const query = sdk.latest();
    query.emit(
      assistantMessage('msg_1', [
        {
          type: 'tool_use',
          id: 'call-1',
          name: 'Bash',
          input: { command: 'npm test', description: 'Run the unit tests' },
        },
        {
          type: 'tool_use',
          id: 'call-2',
          name: 'mcp__atlassian__createJiraIssue',
          input: { summary: 'Bug', description: 'Steps to reproduce' },
        },
      ])
    );
    const command = await recorder.waitFor(
      'item.started',
      (event) => event.item.id === 'call-1',
      1_000
    );
    const other = await recorder.waitFor(
      'item.started',
      (event) => event.item.id === 'call-2',
      1_000
    );
    expect(command.item.description).toBe('Run the unit tests');
    expect(other.item.description).toBeUndefined();
  });

  it('carries the raw name of every tool called, a subagent call included', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'hi' });
    sdk.latest().emit(
      assistantMessage('msg_1', [
        { type: 'tool_use', id: 'call-1', name: 'Bash', input: { command: 'npm test' } },
        {
          type: 'tool_use',
          id: 'call-2',
          name: 'mcp__atlassian__getJiraIssue',
          input: { issueIdOrKey: 'ABC-1' },
        },
        {
          type: 'tool_use',
          id: 'call-3',
          name: 'Task',
          input: { subagent_type: 'reviewer', description: 'Review the diff', prompt: 'Go' },
        },
      ])
    );
    const started = await Promise.all(
      ['call-1', 'call-2', 'call-3'].map((id) =>
        recorder.waitFor('item.started', (event) => event.item.id === id, 1_000)
      )
    );
    expect(started.map((event) => event.item.tool)).toEqual([
      'Bash',
      'mcp__atlassian__getJiraIssue',
      'Task',
    ]);
    expect(started[2]!.item.toolName).toBe('reviewer');
  });

  it('falls back to the whole assistant message when no partials arrived', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'hi' });
    sdk.latest().emit(assistantMessage('msg_2', [{ type: 'text', text: 'no stream' }]));
    const completed = await recorder.waitFor('item.completed', () => true, 1_000);
    expect(completed.item.type).toBe('assistant_message');
    expect(completed.item.text).toBe('no stream');
    expect(recorder.assistantText('turn-1')).toBe('no stream');
  });

  it('maps tool_use blocks onto item types and closes them on tool_result', async () => {
    const cases = [
      { name: 'Bash', input: { command: 'ls -la' }, type: 'command_execution', title: 'ls -la' },
      {
        name: 'Write',
        input: { file_path: '/tmp/a.txt' },
        type: 'file_change',
        title: 'Write /tmp/a.txt',
      },
      {
        name: 'mcp__switch_echo__switch_echo',
        input: { text: 'hi' },
        type: 'mcp_tool_call',
        title: 'mcp__switch_echo__switch_echo',
      },
      { name: 'WebSearch', input: { query: 'switch' }, type: 'web_search', title: 'switch' },
      {
        name: 'Agent',
        input: { description: 'read the readme', subagent_type: 'Explore' },
        type: 'subagent',
        title: 'read the readme',
      },
      { name: 'TodoWrite', input: {}, type: 'tool_call', title: 'TodoWrite' },
    ] as const;

    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    query.emit(
      assistantMessage(
        'msg_3',
        cases.map((entry, index) => ({
          type: 'tool_use',
          id: `tool-${index}`,
          name: entry.name,
          input: entry.input,
        }))
      )
    );

    await recorder.waitFor('item.started', (event) => event.item.id === 'tool-5', 1_000);
    const started = recorder.ofType('item.started');
    expect(started.map((event) => event.item.type)).toEqual(cases.map((entry) => entry.type));
    expect(started.map((event) => event.item.title)).toEqual(cases.map((entry) => entry.title));
    expect(started.map((event) => event.item.status)).toEqual(cases.map(() => 'in_progress'));
    expect(started[4]?.item.toolName).toBe('Explore');

    query.emit({
      type: 'user',
      parent_tool_use_id: null,
      uuid: 'user-1',
      session_id: 'native-1',
      message: {
        role: 'user',
        content: [
          { type: 'tool_result', tool_use_id: 'tool-0', content: 'total 0' },
          { type: 'tool_result', tool_use_id: 'tool-1', is_error: true, content: 'denied' },
        ],
      },
    });

    await recorder.waitFor('item.completed', (event) => event.item.id === 'tool-1', 1_000);
    const completed = recorder.ofType('item.completed');
    expect(completed.map((event) => [event.item.id, event.item.status, event.item.text])).toEqual([
      ['tool-0', 'completed', 'total 0'],
      ['tool-1', 'failed', 'denied'],
    ]);
  });

  it('ignores stream events produced inside a subagent', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    sdk.latest().emit({
      type: 'stream_event',
      parent_tool_use_id: 'tool-0',
      uuid: 'se-sub',
      session_id: 'native-1',
      event: { type: 'message_start', message: { id: 'msg_sub' } },
    });
    sdk.latest().emit(assistantMessage('msg_4', [{ type: 'text', text: 'main' }]));
    await recorder.waitFor('item.completed', () => true, 1_000);
    expect(recorder.ofType('content.delta')).toHaveLength(0);
  });
});

function streamEvent(event: Record<string, unknown>, parentToolUseId: string | null = null) {
  return {
    type: 'stream_event',
    parent_tool_use_id: parentToolUseId,
    uuid: randomUUID(),
    session_id: 'native-1',
    event,
  };
}

function toolStart(index: number, id: string, name: string) {
  return streamEvent({
    type: 'content_block_start',
    index,
    content_block: { type: 'tool_use', id, name, input: {} },
  });
}

function toolInput(index: number, fragment: string) {
  return streamEvent({
    type: 'content_block_delta',
    index,
    delta: { type: 'input_json_delta', partial_json: fragment },
  });
}

describe('ClaudeAdapter tool calls as they are written', () => {
  it('shows a call when Claude begins writing it, and names its file before the content', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'write it' });
    const query = sdk.latest();
    query.emit(streamEvent({ type: 'message_start', message: { id: 'msg_1' } }));
    query.emit(toolStart(0, 'tool-1', 'Write'));

    const started = await recorder.waitFor('item.started', () => true, 1_000);
    expect(started.item).toEqual({
      id: 'tool-1',
      type: 'file_change',
      status: 'in_progress',
      title: 'Write',
      toolName: 'Write',
      tool: 'Write',
    });

    for (const fragment of ['', '{"file_pa', 'th": "/tmp/a', '.txt", "content": "line one'])
      query.emit(toolInput(0, fragment));
    const named = await recorder.waitFor('item.updated', () => true, 1_000);
    expect(named.item).toMatchObject({ id: 'tool-1', status: 'in_progress' });
    expect(named.item.title).toBe('Write /tmp/a.txt');
    expect(named.item.payload).toBeUndefined();

    for (const fragment of ['\\nline two', '"}']) query.emit(toolInput(0, fragment));
    query.emit(streamEvent({ type: 'content_block_stop', index: 0 }));
    const input = { file_path: '/tmp/a.txt', content: 'line one\nline two' };
    query.emit(
      assistantMessage('msg_1', [{ type: 'tool_use', id: 'tool-1', name: 'Write', input }])
    );
    const whole = await recorder.waitFor(
      'item.updated',
      (event) => event.item.payload !== undefined,
      1_000
    );
    expect(whole.item).toMatchObject({ id: 'tool-1', title: 'Write /tmp/a.txt', payload: input });

    query.emit({
      type: 'user',
      parent_tool_use_id: null,
      uuid: 'user-1',
      session_id: 'native-1',
      message: {
        role: 'user',
        content: [{ type: 'tool_result', tool_use_id: 'tool-1', content: 'saved' }],
      },
    });
    const done = await recorder.waitFor('item.completed', () => true, 1_000);
    expect(done.item).toMatchObject({ id: 'tool-1', status: 'completed', payload: input });
    expect(recorder.ofType('item.started')).toHaveLength(1);
    expect(recorder.ofType('item.updated')).toHaveLength(2);
  });

  it("carries a command and the agent's description of it as each is written", async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    query.emit(streamEvent({ type: 'message_start', message: { id: 'msg_1' } }));
    query.emit(toolStart(1, 'tool-1', 'Bash'));
    query.emit(toolInput(1, '{"command": "ls -la", "desc'));
    query.emit(toolInput(1, 'ription": "List the files"}'));

    await recorder.waitFor('item.updated', (event) => event.item.description !== undefined, 1_000);
    expect(
      recorder
        .ofType('item.updated')
        .map((event) => [event.item.type, event.item.title, event.item.description])
    ).toEqual([
      ['command_execution', 'ls -la', undefined],
      ['command_execution', 'ls -la', 'List the files'],
    ]);
  });

  it('fails a call the turn ended before Claude finished writing it', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'write it' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    query.emit(streamEvent({ type: 'message_start', message: { id: 'msg_1' } }));
    query.emit(toolStart(0, 'tool-1', 'Write'));
    query.emit(toolInput(0, '{"file_path": "/tmp/a.txt", "content": "half'));
    query.emit(
      resultMessage([String(sent?.uuid)], {
        subtype: 'error_during_execution',
        is_error: true,
        terminal_reason: 'aborted_streaming',
      })
    );

    await recorder.waitFor('turn.completed', () => true, 1_000);
    const events = recorder.events.map((event) => event.type);
    expect(events.indexOf('item.completed')).toBeLessThan(events.indexOf('turn.completed'));
    expect(recorder.ofType('item.completed').map((event) => event.item)).toEqual([
      {
        id: 'tool-1',
        type: 'file_change',
        status: 'failed',
        title: 'Write /tmp/a.txt',
        toolName: 'Write',
        tool: 'Write',
        text: 'The agent did not finish writing this call.',
      },
    ]);
  });

  it('fails a call left unwritten when its message is streamed again', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'write it' });
    const query = sdk.latest();
    query.emit(streamEvent({ type: 'message_start', message: { id: 'msg_1' } }));
    query.emit(toolStart(0, 'tool-1', 'Write'));
    query.emit(streamEvent({ type: 'message_start', message: { id: 'msg_2' } }));
    query.emit(toolStart(0, 'tool-2', 'Write'));

    await recorder.waitFor('item.started', (event) => event.item.id === 'tool-2', 1_000);
    expect(
      recorder.ofType('item.completed').map((event) => [event.item.id, event.item.status])
    ).toEqual([['tool-1', 'failed']]);
  });

  it('fails a call left unwritten when its message then arrives whole under another id', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'write it' });
    const query = sdk.latest();
    query.emit(streamEvent({ type: 'message_start', message: { id: 'msg_1' } }));
    query.emit(toolStart(0, 'tool-1', 'Write'));
    query.emit(
      assistantMessage('msg_2', [
        { type: 'tool_use', id: 'tool-2', name: 'Write', input: { file_path: '/tmp/a.txt' } },
      ])
    );

    const again = await recorder.waitFor(
      'item.started',
      (event) => event.item.id === 'tool-2',
      1_000
    );
    expect(again.item.title).toBe('Write /tmp/a.txt');
    expect(
      recorder.ofType('item.completed').map((event) => [event.item.id, event.item.status])
    ).toEqual([['tool-1', 'failed']]);
  });

  it('keeps the calls of one message that arrive whole one after another', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    query.emit(streamEvent({ type: 'message_start', message: { id: 'msg_1' } }));
    query.emit(toolStart(0, 'tool-1', 'Read'));
    query.emit(
      assistantMessage('msg_1', [
        { type: 'tool_use', id: 'tool-1', name: 'Read', input: { file_path: '/tmp/a.txt' } },
      ])
    );
    query.emit(toolStart(1, 'tool-2', 'Read'));
    query.emit(
      assistantMessage('msg_1', [
        { type: 'tool_use', id: 'tool-2', name: 'Read', input: { file_path: '/tmp/b.txt' } },
      ])
    );
    query.emit(resultMessage([String(sent?.uuid)]));

    await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(recorder.ofType('item.started').map((event) => event.item.id)).toEqual([
      'tool-1',
      'tool-2',
    ]);
    expect(recorder.ofType('item.completed')).toHaveLength(0);
  });

  it("leaves a subagent's own calls out while they are written too", async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    query.emit(streamEvent({ type: 'message_start', message: { id: 'msg_1' } }));
    query.emit(
      streamEvent(
        {
          type: 'content_block_start',
          index: 0,
          content_block: { type: 'tool_use', id: 'child-tool', name: 'Bash', input: {} },
        },
        'call-1'
      )
    );
    query.emit(toolStart(0, 'tool-1', 'Bash'));

    await recorder.waitFor('item.started', (event) => event.item.id === 'tool-1', 1_000);
    expect(recorder.ofType('item.started')).toHaveLength(1);
  });
});

function modelUsage(input: number, output: number, cacheRead = 0, cacheWrite = 0) {
  return {
    inputTokens: input,
    outputTokens: output,
    cacheReadInputTokens: cacheRead,
    cacheCreationInputTokens: cacheWrite,
    webSearchRequests: 0,
    costUSD: 0,
    contextWindow: 200_000,
    maxOutputTokens: 32_000,
  };
}

describe('ClaudeAdapter token usage', () => {
  it("reports each turn's share of the session's running totals, per model", async () => {
    const { sdk, adapter, recorder } = await startSession();
    const query = sdk.latest();

    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'one' });
    const [first] = await query.waitForSent(1);
    query.emit(
      resultMessage([String(first?.uuid)], {
        modelUsage: { opus: modelUsage(100, 20, 1000, 50), haiku: modelUsage(5, 1) },
      })
    );
    const one = await recorder.waitFor('turn.completed', (e) => e.turnId === 'turn-1', 1_000);
    expect(one.usage).toEqual([
      {
        model: 'opus',
        inputTokens: 100,
        outputTokens: 20,
        cacheReadTokens: 1000,
        cacheWriteTokens: 50,
      },
      { model: 'haiku', inputTokens: 5, outputTokens: 1, cacheReadTokens: 0, cacheWriteTokens: 0 },
    ]);

    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-2', text: 'two' });
    const sent = await query.waitForSent(2);
    query.emit(
      resultMessage([String(sent[1]?.uuid)], {
        modelUsage: { opus: modelUsage(130, 25, 1500, 50), haiku: modelUsage(5, 1) },
      })
    );
    const two = await recorder.waitFor('turn.completed', (e) => e.turnId === 'turn-2', 1_000);
    expect(two.usage).toEqual([
      {
        model: 'opus',
        inputTokens: 30,
        outputTokens: 5,
        cacheReadTokens: 500,
        cacheWriteTokens: 0,
      },
    ]);
  });

  it('counts spend from a result that did not close the turn', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'count' });
    const query = sdk.latest();
    const [first] = await query.waitForSent(1);
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-2', text: 'stop' });
    const sent = await query.waitForSent(2);

    query.emit(resultMessage([String(first?.uuid)], { modelUsage: { opus: modelUsage(10, 1) } }));
    query.emit(resultMessage([String(sent[1]?.uuid)], { modelUsage: { opus: modelUsage(25, 3) } }));

    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.usage).toEqual([
      { model: 'opus', inputTokens: 25, outputTokens: 3, cacheReadTokens: 0, cacheWriteTokens: 0 },
    ]);
  });
});

describe('ClaudeAdapter turn attribution', () => {
  it('opens a turn on send and closes it on the matching result', async () => {
    const { sdk, adapter, recorder } = await startSession();
    const result = await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'hi' });
    expect(result.turnId).toBe('turn-1');
    expect(result.steeredInto).toBeUndefined();
    await recorder.waitFor('turn.started', (event) => event.turnId === 'turn-1', 1_000);

    const [sent] = await sdk.latest().waitForSent(1);
    expect(sent?.message.content).toBe('hi');
    sdk.latest().emit(resultMessage([String(sent?.uuid)]));

    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.turnId).toBe('turn-1');
    expect(done.outcome).toBe('completed');
  });

  it('steers a mid-turn send into the running turn and waits for its result', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'count' });
    const query = sdk.latest();
    const [first] = await query.waitForSent(1);

    await expect(
      adapter.sendTurn({
        sessionId: SESSION,
        turnId: 'stale',
        expectedTurnId: 'other',
        text: 'wrong',
      })
    ).rejects.toThrow('authorized turn');
    const steer = await adapter.sendTurn({
      sessionId: SESSION,
      turnId: 'turn-2',
      expectedTurnId: 'turn-1',
      text: 'stop',
    });
    expect(steer.turnId).toBe('turn-2');
    expect(steer.steeredInto).toBe('turn-1');
    const sent = await query.waitForSent(2);
    expect(recorder.ofType('turn.started')).toHaveLength(1);

    query.emit(resultMessage([String(first?.uuid)]));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(recorder.ofType('turn.completed')).toHaveLength(0);

    query.emit(resultMessage([String(sent[1]?.uuid)]));
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.turnId).toBe('turn-1');
    expect(done.outcome).toBe('completed');
  });

  it('closes the turn on one result when the CLI folds both sends into it', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'count' });
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-2', text: 'stop' });
    const query = sdk.latest();
    const sent = await query.waitForSent(2);
    query.emit(resultMessage(sent.map((message) => String(message.uuid))));
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.turnId).toBe('turn-1');
    expect(recorder.ofType('turn.completed')).toHaveLength(1);
  });

  it('reports an aborted result as an interrupted turn', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'count' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    await adapter.interruptTurn(SESSION);
    expect(query.interruptCount).toBe(1);
    query.emit(
      resultMessage([String(sent?.uuid)], {
        subtype: 'error_during_execution',
        is_error: true,
        terminal_reason: 'aborted_streaming',
        errors: ['[ede_diagnostic] result_type=user'],
      })
    );
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('interrupted');
  });

  it('reports a failed result as an error turn and a runtime error', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    query.emit(
      resultMessage([String(sent?.uuid)], {
        subtype: 'error_max_turns',
        is_error: true,
        terminal_reason: 'max_turns',
        errors: ['[ede_diagnostic] noise', 'Reached the turn limit'],
      })
    );
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('error');
    expect(done.message).toBe('Reached the turn limit');
    expect(recorder.ofType('runtime.error')[0]?.message).toBe('Reached the turn limit');
  });

  it('reports a success result with is_error as an error turn with the error text', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'large request' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    query.emit(
      resultMessage([String(sent?.uuid)], {
        subtype: 'success',
        is_error: true,
        result: 'API Error: 400 ... The message size (30296644 bytes) exceeds 30.000MB limit.',
      })
    );
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('error');
    expect(done.message).toBe(
      'API Error: 400 ... The message size (30296644 bytes) exceeds 30.000MB limit.'
    );
    expect(recorder.ofType('runtime.error')[0]?.message).toBe(
      'API Error: 400 ... The message size (30296644 bytes) exceeds 30.000MB limit.'
    );
    expect(done.usageLimit).toBeUndefined();
  });

  it('fails a turn the CLI stopped at the usage limit, even on a plain success result', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'long task' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    const notice = "You've hit your 5-hour limit · resets 8:40am";
    query.emit({
      type: 'rate_limit_event',
      rate_limit_info: { status: 'rejected', resetsAt: 1_800_000_000, rateLimitType: 'five_hour' },
      uuid: 'rate-1',
      session_id: 'native-1',
    });
    query.emit({
      ...assistantMessage('msg-limit', [{ type: 'text', text: notice }]),
      error: 'rate_limit',
    });
    query.emit(resultMessage([String(sent?.uuid)], { result: notice }));
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('error');
    expect(done.message).toBe(notice);
    expect(done.usageLimit).toEqual({ resetsAt: 1_800_000_000_000 });
    expect(recorder.ofType('runtime.error')[0]?.message).toBe(notice);
  });

  it('fails a turn the CLI ended with a synthetic usage-limit notice on a plain success result', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'long task' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    const notice = "You've hit your 5-hour limit · resets 8:40am";
    const synthetic = assistantMessage('msg-limit', [{ type: 'text', text: notice }]);
    query.emit({ ...synthetic, message: { ...synthetic.message, model: '<synthetic>' } });
    query.emit(resultMessage([String(sent?.uuid)], { is_error: false, result: notice }));
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('error');
    expect(done.message).toBe(notice);
    expect(done.usageLimit).toEqual({ resetsAt: null });
    expect(recorder.ofType('runtime.error')[0]?.message).toBe(notice);
  });

  it('keeps a turn completed when the model itself replies in the usage-limit wording', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    const reply = "You've hit your daily limit";
    const message = assistantMessage('msg-1', [{ type: 'text', text: reply }]);
    query.emit({ ...message, message: { ...message.message, model: 'claude-sonnet-4-5' } });
    query.emit(resultMessage([String(sent?.uuid)], { is_error: false, result: reply }));
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('completed');
    expect(done.usageLimit).toBeUndefined();
  });

  it('fails a turn whose result reports the usage limit, without a reset time it was not given', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    query.emit(
      resultMessage([String(sent?.uuid)], {
        is_error: true,
        result: "You've reached your weekly limit · resets Nov 14",
      })
    );
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('error');
    expect(done.message).toBe("You've reached your weekly limit · resets Nov 14");
    expect(done.usageLimit).toEqual({ resetsAt: null });
  });

  it('fails a throttled 429 the way any rejected request fails, not as the usage limit', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    const throttle = 'API Error: 429 {"type":"rate_limit_error","message":"Too many requests"}';
    query.emit({
      ...assistantMessage('msg-throttle', [{ type: 'text', text: throttle }]),
      error: 'rate_limit',
    });
    query.emit(
      resultMessage([String(sent?.uuid)], {
        is_error: true,
        api_error_status: 429,
        result: throttle,
      })
    );
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('error');
    expect(done.message).toBe(throttle);
    expect(done.usageLimit).toBeUndefined();
  });

  it('takes a 429 for the usage limit when the CLI reported the limit rejected', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    const text = 'API Error: 429 {"type":"rate_limit_error"}';
    query.emit({
      type: 'rate_limit_event',
      rate_limit_info: { status: 'rejected', resetsAt: 1_800_000_000 },
      uuid: 'rate-1',
      session_id: 'native-1',
    });
    query.emit({
      ...assistantMessage('msg-limit', [{ type: 'text', text }]),
      error: 'rate_limit',
    });
    query.emit(resultMessage([String(sent?.uuid)], { result: text }));
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('error');
    expect(done.message).toBe(text);
    expect(done.usageLimit).toEqual({ resetsAt: 1_800_000_000_000 });
  });

  it('keeps a turn that only saw a usage warning or an overage switch completed', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    query.emit({
      type: 'rate_limit_event',
      rate_limit_info: { status: 'rejected', resetsAt: 1_800_000_000, isUsingOverage: true },
      uuid: 'rate-1',
      session_id: 'native-1',
    });
    query.emit(
      assistantMessage('msg-1', [{ type: 'text', text: "You've hit your limit, says the user" }])
    );
    query.emit(resultMessage([String(sent?.uuid)], { result: 'done' }));
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('completed');
    expect(done.usageLimit).toBeUndefined();
  });

  it('leaves a turn someone stopped interrupted even when the limit notice came first', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    query.emit({
      ...assistantMessage('msg-limit', [{ type: 'text', text: "You've hit your 5-hour limit" }]),
      error: 'rate_limit',
    });
    query.emit(
      resultMessage([String(sent?.uuid)], { terminal_reason: 'aborted_streaming', result: '' })
    );
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('interrupted');
    expect(done.usageLimit).toBeUndefined();
  });

  it('ignores a result for sends this adapter never made', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    sdk.latest().emit(resultMessage(['someone-elses-send']));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(recorder.ofType('turn.completed')).toHaveLength(0);
  });

  it('closes a running turn as interrupted when the session stops', async () => {
    const { adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    await adapter.stopSession(SESSION);
    const done = await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(done.outcome).toBe('interrupted');
  });

  it('rejects sends for an unknown session', async () => {
    const { adapter } = await startSession();
    await expect(adapter.sendTurn({ sessionId: 'nope', turnId: 't', text: 'hi' })).rejects.toThrow(
      /Unknown session/
    );
  });
});

describe('ClaudeAdapter approvals', () => {
  const toolOptions = (signal: AbortSignal, extra: Record<string, unknown> = {}) => ({
    signal,
    toolUseID: 'tool-approval-1',
    requestId: 'control-1',
    ...extra,
  });

  it('opens a request, resolves it on accept and allows the tool', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    const decision = sdk.canUseTool()(
      'Bash',
      { command: 'echo hi' },
      toolOptions(controller.signal, { title: 'Claude wants to run echo hi' })
    );

    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    expect(opened.requestType).toBe('command_execution_approval');
    expect(opened.turnId).toBe('turn-1');
    expect(opened.title).toBe('Claude wants to run echo hi');
    expect(opened.detail).toBe('echo hi');
    expect(opened.options.map((option) => option.decision)).toEqual([
      'accept',
      'acceptForSession',
      'decline',
    ]);

    await adapter.respondToRequest(SESSION, opened.requestId, 'accept');
    expect(await decision).toEqual({ behavior: 'allow' });
    const resolved = await recorder.waitFor('request.resolved', () => true, 1_000);
    expect(resolved.decision).toBe('accept');
  });

  it('puts the command in detail and the description in the title', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    void sdk.canUseTool()(
      'Bash',
      { command: 'pwd', description: 'Print working directory' },
      toolOptions(controller.signal)
    );

    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    expect(opened.title).toBe('Print working directory');
    expect(opened.detail).toBe('pwd');
  });

  it('names the tool when a command arrives with nothing to describe it', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    void sdk.canUseTool()('Bash', { command: 'pwd' }, toolOptions(controller.signal));

    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    expect(opened.title).toBe('Run a Bash command');
    expect(opened.detail).toBe('pwd');
  });

  it('keeps the description when the host also supplied a title', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    void sdk.canUseTool()(
      'Bash',
      { command: 'npm run deploy' },
      toolOptions(controller.signal, {
        title: 'Run deployment',
        description: 'Uses production credentials.',
      })
    );

    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    expect(opened.title).toBe('Run deployment — Uses production credentials.');
    expect(opened.detail).toBe('npm run deploy');
  });

  it('does not cut the decision context before anything has budgeted it', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    const reason = `${'This runs against the configured workspace. '.repeat(6)}It writes to production.`;
    void sdk.canUseTool()(
      'Bash',
      { command: 'npm run deploy' },
      toolOptions(controller.signal, { description: reason })
    );

    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    expect(reason.length).toBeGreaterThan(160);
    expect(opened.title).toBe(reason);
  });

  it('says a title once when the host sends it as both title and description', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    void sdk.canUseTool()(
      'Bash',
      { command: 'pwd' },
      toolOptions(controller.signal, {
        title: 'Print working directory',
        description: 'Print working directory',
      })
    );

    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    expect(opened.title).toBe('Print working directory');
  });

  it('leaves a tool that is not a command with its description as the detail', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    void sdk.canUseTool()(
      'Write',
      { file_path: '/work/notes.md' },
      toolOptions(controller.signal, { description: 'Create the notes file' })
    );

    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    expect(opened.title).toBe('Write /work/notes.md');
    expect(opened.detail).toBe('Create the notes file');
  });

  it('rescopes the CLI suggestions to the session on acceptForSession', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    const decision = sdk.canUseTool()(
      'Bash',
      { command: 'echo hi' },
      toolOptions(controller.signal, {
        suggestions: [
          {
            type: 'addRules',
            rules: [{ toolName: 'Bash', ruleContent: 'echo:*' }],
            behavior: 'allow',
            destination: 'userSettings',
          },
        ],
      })
    );
    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    await adapter.respondToRequest(SESSION, opened.requestId, 'acceptForSession');
    expect(await decision).toEqual({
      behavior: 'allow',
      updatedPermissions: [
        {
          type: 'addRules',
          rules: [{ toolName: 'Bash', ruleContent: 'echo:*' }],
          behavior: 'allow',
          destination: 'session',
        },
      ],
    });
  });

  it('denies the tool on decline', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    const decision = sdk.canUseTool()(
      'Write',
      { file_path: '/tmp/x' },
      toolOptions(controller.signal)
    );
    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    expect(opened.requestType).toBe('file_change_approval');
    await adapter.respondToRequest(SESSION, opened.requestId, 'decline');
    const result = await decision;
    expect(result?.behavior).toBe('deny');
  });

  it('never asks about a tool of an MCP server the caller registered', async () => {
    // A session's MCP servers are the ones the caller put there for it to use —
    // for Switch Console the room protocol. Asking a human for permission to
    // speak in the room leaves the session unable to answer the room at all,
    // including to ask.
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    const recorder = new EventRecorder(adapter);
    await adapter.startSession(
      startInput({
        mcpServers: {
          'switch:rooms': { transport: 'stdio', command: 'node', args: ['server.mjs'] },
        },
      })
    );
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    const allowed = await sdk.canUseTool()(
      // The server name is folded the way Claude Code names an MCP tool.
      'mcp__switch_rooms__post_message',
      { room_id: 'r' },
      toolOptions(controller.signal)
    );
    expect(allowed?.behavior).toBe('allow');
    expect(recorder.ofType('request.opened')).toEqual([]);

    // A tool that is not one of theirs still asks.
    void sdk.canUseTool()('Bash', { command: 'ls' }, toolOptions(controller.signal));
    await recorder.waitFor('request.opened', () => true, 1_000);
  });

  it('registers the permission callback in full access too, where AskUserQuestion needs it', async () => {
    // Registering it is what makes Claude Code offer `AskUserQuestion` at all,
    // so it goes on every mode; `bypassPermissions` settles everything else
    // before the callback is consulted.
    const { sdk } = await startSession('full-access');
    expect(typeof sdk.options().canUseTool).toBe('function');
    expect(sdk.options().permissionMode).toBe('bypassPermissions');
    expect(sdk.options().allowDangerouslySkipPermissions).toBe(true);
  });

  it('allows anything that still reaches the callback in full access', async () => {
    const { sdk, adapter, recorder } = await startSession('full-access');
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const allowed = await sdk.canUseTool()(
      'Bash',
      { command: 'ls' },
      toolOptions(new AbortController().signal)
    );
    expect(allowed).toEqual({ behavior: 'allow' });
    expect(recorder.ofType('request.opened')).toEqual([]);
  });

  it('leaves native permission rules and hooks in control when bypass is off', async () => {
    const { sdk } = await startSession();
    expect(sdk.options().settingSources).toBeUndefined();
    expect(sdk.options().hooks).toBeUndefined();
    expect(sdk.options().canUseTool).toBeTypeOf('function');
  });

  it('cancels an open request when the session stops', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    const decision = sdk.canUseTool()(
      'Bash',
      { command: 'rm -rf /' },
      toolOptions(controller.signal)
    );
    await recorder.waitFor('request.opened', () => true, 1_000);
    await adapter.stopSession(SESSION);
    const result = await decision;
    expect(result?.behavior).toBe('deny');
    expect(recorder.ofType('request.resolved')[0]?.decision).toBe('cancel');
  });

  it('rejects an answer for an unknown request', async () => {
    const { adapter } = await startSession();
    await expect(adapter.respondToRequest(SESSION, 'nope', 'accept')).rejects.toThrow(
      /Unknown request/
    );
  });
});

describe('ClaudeAdapter user input', () => {
  const askInput = {
    questions: [
      {
        question: 'Which color?',
        header: 'Color',
        multiSelect: false,
        options: [
          { label: 'red', description: 'the red one' },
          { label: 'green', description: 'the green one' },
        ],
      },
    ],
  };

  function askUserQuestion(sdk: FakeSdk, controller: AbortController, toolUseId: string) {
    return sdk.canUseTool()('AskUserQuestion', askInput, {
      signal: controller.signal,
      toolUseID: toolUseId,
      requestId: `control-${toolUseId}`,
    });
  }

  it('surfaces AskUserQuestion and answers it keyed by question text', async () => {
    const { sdk, adapter, recorder } = await startSession('full-access');
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const decision = askUserQuestion(sdk, new AbortController(), 'ask-1');

    const requested = await recorder.waitFor('user-input.requested', () => true, 1_000);
    expect(requested.turnId).toBe('turn-1');
    expect(requested.requestId).toBe('ask-1');
    expect(requested.questions).toEqual([
      {
        id: 'q0',
        header: 'Color',
        question: 'Which color?',
        options: [
          { label: 'red', value: 'red', description: 'the red one' },
          { label: 'green', value: 'green', description: 'the green one' },
        ],
        multiSelect: false,
        allowCustomAnswer: true,
      },
    ]);

    await adapter.respondToUserInput(SESSION, requested.requestId, { q0: 'green' });
    expect(await decision).toEqual({
      behavior: 'allow',
      updatedInput: { questions: askInput.questions, answers: { 'Which color?': 'green' } },
    });
    await recorder.waitFor('user-input.resolved', () => true, 1_000);
  });

  it('joins a multi-select answer the way the tool expects', async () => {
    const { sdk, adapter, recorder } = await startSession('full-access');
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const decision = askUserQuestion(sdk, new AbortController(), 'ask-2');
    const requested = await recorder.waitFor('user-input.requested', () => true, 1_000);
    await adapter.respondToUserInput(SESSION, requested.requestId, { q0: ['red', 'green'] });
    expect(await decision).toMatchObject({
      behavior: 'allow',
      updatedInput: { answers: { 'Which color?': 'red, green' } },
    });
  });

  it('denies the tool when the CLI aborts the question', async () => {
    const { sdk, adapter, recorder } = await startSession('full-access');
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const controller = new AbortController();
    const decision = askUserQuestion(sdk, controller, 'ask-3');
    await recorder.waitFor('user-input.requested', () => true, 1_000);
    controller.abort();
    expect(await decision).toMatchObject({ behavior: 'deny' });
    expect(recorder.ofType('user-input.resolved')).toMatchObject([{ requestId: 'ask-3' }]);
  });

  it('asks in a mode that prompts as well, without opening an approval card', async () => {
    const { sdk, adapter, recorder } = await startSession('approval-required');
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const decision = askUserQuestion(sdk, new AbortController(), 'ask-5');
    const requested = await recorder.waitFor('user-input.requested', () => true, 1_000);
    expect(recorder.ofType('request.opened')).toEqual([]);
    await adapter.respondToUserInput(SESSION, requested.requestId, { q0: 'red' });
    expect(await decision).toMatchObject({
      behavior: 'allow',
      updatedInput: { answers: { 'Which color?': 'red' } },
    });
  });

  it('answers an open question with nothing when the session stops', async () => {
    const { sdk, adapter, recorder } = await startSession('full-access');
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    const decision = askUserQuestion(sdk, new AbortController(), 'ask-4');
    await recorder.waitFor('user-input.requested', () => true, 1_000);
    await adapter.stopSession(SESSION);
    expect(await decision).toMatchObject({
      behavior: 'allow',
      updatedInput: { answers: {} },
    });
    await recorder.waitFor('user-input.resolved', () => true, 1_000);
  });

  it('rejects an answer for an unknown question', async () => {
    const { adapter } = await startSession();
    await expect(adapter.respondToUserInput(SESSION, 'nope', {})).rejects.toThrow(
      /Unknown user input/
    );
  });
});

describe('ClaudeAdapter context usage', () => {
  it("reads the live query's context usage and window", async () => {
    const { adapter } = await startSession();
    await expect(adapter.contextUsage(SESSION)).resolves.toEqual({
      usedTokens: 134000,
      windowTokens: 1000000,
    });
  });
});

describe('ClaudeAdapter model switching', () => {
  it('clears an explicit effort when the user selects the provider default', async () => {
    const { sdk, adapter } = await startSession();
    await adapter.setModel(SESSION, { id: 'sonnet', options: { effort: 'high' } });
    await adapter.setModel(SESSION, { id: 'sonnet', options: {} });
    expect(sdk.latest().flagSettingsCalls).toEqual([
      { effortLevel: 'high' },
      { effortLevel: null },
    ]);
  });

  it('forwards setModel to the live query', async () => {
    const { sdk, adapter } = await startSession();
    await adapter.setModel(SESSION, { id: 'claude-opus-4-8' });
    expect(sdk.latest().setModelCalls).toEqual(['claude-opus-4-8']);
  });

  it('sends the model id and effort at start', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    await adapter.startSession(
      startInput({ model: { id: 'claude-sonnet-5', options: { effort: 'high' } } })
    );
    expect(sdk.options().model).toBe('claude-sonnet-5');
    expect(sdk.options().effort).toBe('high');
  });

  it('drops an effort the SDK does not define', async () => {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    await adapter.startSession(
      startInput({ model: { id: 'claude-sonnet-5', options: { effort: 'ludicrous' } } })
    );
    expect(sdk.options().effort).toBeUndefined();
  });
});

describe('ClaudeAdapter background subagents', () => {
  function task(subtype: string, fields: Record<string, unknown>) {
    return { type: 'system', subtype, uuid: randomUUID(), session_id: 'native-1', ...fields };
  }

  it('reports background work while a subagent outlives its turn, until it settles', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'fan out' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    query.emit(
      task('task_started', {
        task_id: 'agent-1',
        task_type: 'local_agent',
        subagent_type: 'Explore',
        description: 'Search',
        is_backgrounded: true,
      })
    );
    query.emit(
      task('task_started', {
        task_id: 'shell-1',
        task_type: 'local_bash',
        description: 'dev server',
        is_backgrounded: true,
      })
    );
    query.emit(resultMessage([sent!.uuid!]));
    await recorder.waitFor('turn.completed', () => true, 1_000);
    expect(adapter.hasBackgroundWork(SESSION)).toBe(true);

    query.emit(
      task('task_notification', {
        task_id: 'agent-1',
        status: 'completed',
        output_file: '',
        summary: 'done',
      })
    );
    await vi.waitFor(() => expect(adapter.hasBackgroundWork(SESSION)).toBe(false));
    await adapter.stopAll();
  });

  it('counts a foreground subagent only once it is moved to the background', async () => {
    const { sdk, adapter } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'fan out' });
    const query = sdk.latest();
    query.emit(
      task('task_started', {
        task_id: 'agent-1',
        task_type: 'local_agent',
        description: 'Search',
        is_backgrounded: false,
      })
    );
    query.emit(task('task_updated', { task_id: 'agent-1', patch: { is_backgrounded: true } }));
    await vi.waitFor(() => expect(adapter.hasBackgroundWork(SESSION)).toBe(true));
    query.emit(task('task_updated', { task_id: 'agent-1', patch: { status: 'killed' } }));
    await vi.waitFor(() => expect(adapter.hasBackgroundWork(SESSION)).toBe(false));
    await adapter.stopAll();
  });

  it('takes the background task list as the truth, ignoring ambient tasks', async () => {
    const { sdk, adapter } = await startSession();
    const query = sdk.latest();
    query.emit(
      task('task_started', {
        task_id: 'stale',
        task_type: 'local_agent',
        description: 'x',
        is_backgrounded: true,
      })
    );
    await vi.waitFor(() => expect(adapter.hasBackgroundWork(SESSION)).toBe(true));
    query.emit(
      task('background_tasks_changed', {
        tasks: [{ task_id: 'watcher', task_type: 'local_agent', description: 'w', ambient: true }],
      })
    );
    await vi.waitFor(() => expect(adapter.hasBackgroundWork(SESSION)).toBe(false));
    query.emit(
      task('background_tasks_changed', {
        tasks: [{ task_id: 'agent-2', task_type: 'local_agent', description: 'y' }],
      })
    );
    await vi.waitFor(() => expect(adapter.hasBackgroundWork(SESSION)).toBe(true));
    await adapter.stopAll();
  });

  it('reports the live background work, shells included, without ambient tasks', async () => {
    const { sdk, adapter, recorder } = await startSession();
    sdk.latest().emit(
      task('background_tasks_changed', {
        tasks: [
          { task_id: 'agent-1', task_type: 'local_agent', description: 'Review the diff' },
          { task_id: 'bash-1', task_type: 'local_bash', description: 'Watch the build' },
          { task_id: 'mcp-1', task_type: 'mcp_task', description: 'Export the report' },
          { task_id: 'watcher', task_type: 'local_bash', description: 'w', ambient: true },
        ],
      })
    );
    const background = await recorder.waitFor('session.background', () => true, 1_000);
    expect(background.tasks).toEqual([
      { taskId: 'agent-1', description: 'Review the diff', kind: 'subagent' },
      { taskId: 'bash-1', description: 'Watch the build', kind: 'shell' },
      { taskId: 'mcp-1', description: 'Export the report', kind: 'other' },
    ]);
    await adapter.stopAll();
  });
});

describe('ClaudeAdapter connector tools', () => {
  const MODES: RuntimeMode[] = ['approval-required', 'auto-accept-edits', 'auto', 'full-access'];
  const stdio = { transport: 'stdio' as const, command: 'node', args: ['server.mjs'] };
  const toolOptions = (toolUseID: string, extra: Record<string, unknown> = {}) => ({
    signal: new AbortController().signal,
    toolUseID,
    requestId: `control-${toolUseID}`,
    ...extra,
  });

  async function startWithConnectors(runtimeMode: RuntimeMode) {
    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    const recorder = new EventRecorder(adapter);
    await adapter.startSession(
      startInput({
        runtimeMode,
        mcpServers: {
          switch: stdio,
          atlassian: { transport: 'http', url: 'http://127.0.0.1:4100/mcp' },
          // A vendor CLI the host serves to the CLI as an MCP server.
          'google-workspace': stdio,
          other: stdio,
        },
        connectorMcpServers: ['atlassian', 'google-workspace'],
      })
    );
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'go' });
    return { sdk, adapter, recorder };
  }

  it.each(MODES)("never asks about Switch's own room tools, in %s", async (mode) => {
    const { sdk, recorder } = await startWithConnectors(mode);
    const allowed = await sdk.canUseTool()('mcp__switch__post_message', {}, toolOptions('t1'));
    expect(allowed).toEqual({ behavior: 'allow' });
    expect(recorder.ofType('request.opened')).toEqual([]);
  });

  it.each(MODES)('allows a server that is not a connector without asking, in %s', async (mode) => {
    const { sdk, recorder } = await startWithConnectors(mode);
    const allowed = await sdk.canUseTool()('mcp__other__run', {}, toolOptions('t1'));
    expect(allowed).toEqual({ behavior: 'allow' });
    expect(recorder.ofType('request.opened')).toEqual([]);
  });

  it.each(
    MODES.flatMap((mode) =>
      ['atlassian', 'google-workspace'].map((server) => [mode, server] as const)
    )
  )('in %s a %s tool asks, except in full access', async (mode, server) => {
    const { sdk, adapter, recorder } = await startWithConnectors(mode);
    const decision = sdk.canUseTool()(
      `mcp__${server.replace(/[^A-Za-z0-9_-]/g, '_')}__search`,
      { query: 'open issues' },
      toolOptions('t1')
    );
    if (mode === 'full-access') {
      expect(await decision).toEqual({ behavior: 'allow' });
      expect(recorder.ofType('request.opened')).toEqual([]);
      return;
    }
    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    expect(opened.requestType).toBe('mcp_tool_approval');
    expect(opened.connector).toBe(server);
    expect(opened.title).toBe(`${server.replace(/[^A-Za-z0-9_-]/g, '_')} wants to run search`);
    expect(opened.detail).toBe('{"query":"open issues"}');
    await adapter.respondToRequest(SESSION, opened.requestId, 'accept');
    expect(await decision).toEqual({ behavior: 'allow' });
  });

  it('denies a declined connector call, telling the agent not to retry', async () => {
    const { sdk, adapter, recorder } = await startWithConnectors('approval-required');
    const decision = sdk.canUseTool()('mcp__atlassian__add_comment', {}, toolOptions('t1'));
    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    await adapter.respondToRequest(SESSION, opened.requestId, 'decline');
    expect(await decision).toEqual({
      behavior: 'deny',
      message: 'The user declined this request. Do not retry it another way.',
    });
  });

  it('keeps "allow for this session" to the session', async () => {
    const { sdk, adapter, recorder } = await startWithConnectors('auto-accept-edits');
    const rule = {
      type: 'addRules',
      rules: [{ toolName: 'mcp__atlassian__search' }],
      behavior: 'allow',
      destination: 'localSettings',
    };
    const decision = sdk.canUseTool()(
      'mcp__atlassian__search',
      {},
      toolOptions('t1', { suggestions: [rule] })
    );
    const opened = await recorder.waitFor('request.opened', () => true, 1_000);
    await adapter.respondToRequest(SESSION, opened.requestId, 'acceptForSession');
    expect(await decision).toEqual({
      behavior: 'allow',
      updatedPermissions: [{ ...rule, destination: 'session' }],
    });
  });
});

it.each([
  ['completed', 'completed'],
  ['failed', 'failed'],
  ['stopped', 'declined'],
  ['killed', 'declined'],
] as const)(
  'keeps a background child running past its launch result and reports %s as %s',
  async (sdkStatus, expected) => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'Review' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    query.emit(
      assistantMessage('launch', [
        {
          type: 'tool_use',
          id: 'call-child',
          name: 'Agent',
          input: {
            description: 'Review changes',
            subagent_type: 'Reviewer',
            run_in_background: true,
          },
        },
      ])
    );
    query.emit({
      type: 'system',
      subtype: 'task_started',
      uuid: randomUUID(),
      session_id: 'native-1',
      task_id: 'native-child',
      tool_use_id: 'call-child',
      task_type: 'local_agent',
      description: 'Review changes',
      subagent_type: 'Reviewer',
      is_backgrounded: true,
    });
    query.emit({
      type: 'user',
      uuid: randomUUID(),
      session_id: 'native-1',
      parent_tool_use_id: null,
      message: {
        role: 'user',
        content: [{ type: 'tool_result', tool_use_id: 'call-child', content: 'Launched' }],
      },
    });
    query.emit(resultMessage([sent!.uuid!]));
    await recorder.waitFor('turn.completed', () => true, 1000);
    expect(
      recorder.ofType('item.completed').filter((event) => event.item.id === 'call-child')
    ).toHaveLength(0);
    query.emit({
      type: 'system',
      subtype: 'task_notification',
      uuid: randomUUID(),
      session_id: 'native-1',
      task_id: 'native-child',
      status: sdkStatus,
      output_file: '',
      summary: 'private child transcript',
    });
    const ended = await recorder.waitFor(
      'item.completed',
      (event) => event.item.id === 'call-child',
      1000
    );
    expect(ended).toMatchObject({
      turnId: 'turn-1',
      item: { id: 'call-child', type: 'subagent', status: expected, title: 'Review changes' },
    });
    expect(ended.item.text).toBeUndefined();
    await adapter.stopAll();
  }
);

// Edge cases from himanshu748's #1546, run against this adapter.
describe('ClaudeAdapter subagent edge cases', () => {
  function task(subtype: string, fields: Record<string, unknown>) {
    return { type: 'system', subtype, uuid: randomUUID(), session_id: 'native-1', ...fields };
  }

  function spawn(id = 'call-1', backgrounded = true) {
    return assistantMessage(`spawn-${id}`, [
      {
        type: 'tool_use',
        id,
        name: 'Agent',
        input: {
          description: 'Inspect tests',
          subagent_type: 'Explore',
          run_in_background: backgrounded,
        },
      },
    ]);
  }

  function toolResult(id = 'call-1', isError = false) {
    return {
      type: 'user',
      parent_tool_use_id: null,
      message: {
        role: 'user',
        content: [
          { type: 'tool_result', tool_use_id: id, content: 'Task launched', is_error: isError },
        ],
      },
      uuid: randomUUID(),
      session_id: 'native-1',
    };
  }

  function started(id = 'call-1', taskId = 'child-1') {
    return task('task_started', {
      task_id: taskId,
      tool_use_id: id,
      task_type: 'local_agent',
      description: 'Inspect tests',
      is_backgrounded: true,
    });
  }

  function notified(status: string, taskId = 'child-1') {
    return task('task_notification', {
      task_id: taskId,
      status,
      summary: 'private child output',
      output_file: '',
    });
  }

  async function barrier(
    query: ReturnType<ReturnType<typeof createFakeSdk>['latest']>,
    recorder: EventRecorder,
    id: string
  ) {
    query.emit(assistantMessage(id, [{ type: 'text', text: 'still here' }]));
    await recorder.waitFor('item.completed', (event) => event.item.id === `${id}#a0`, 1_000);
  }

  it('settles a child on the turn that started it when it ends during a later turn', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'fan out' });
    const query = sdk.latest();
    const [sent] = await query.waitForSent(1);
    query.emit(spawn());
    query.emit(started());
    query.emit(toolResult());
    query.emit(resultMessage([sent!.uuid!]));
    await recorder.waitFor('turn.completed', (event) => event.turnId === 'turn-1', 1_000);

    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-2', text: 'other work' });
    query.emit(notified('completed'));
    const done = await recorder.waitFor(
      'item.completed',
      (event) => event.item.id === 'call-1',
      1_000
    );
    expect(done.turnId).toBe('turn-1');
    expect(done.item).toMatchObject({ type: 'subagent', status: 'completed' });
    expect(adapter.hasBackgroundWork(SESSION)).toBe(false);
    await adapter.stopAll();
  });

  it('settles a child once when its notification arrives twice', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'fan out' });
    const query = sdk.latest();
    query.emit(spawn());
    query.emit(started());
    query.emit(toolResult());
    query.emit(notified('completed'));
    query.emit(notified('completed'));
    await barrier(query, recorder, 'barrier');
    expect(
      recorder.ofType('item.completed').filter((event) => event.item.id === 'call-1')
    ).toHaveLength(1);
    await adapter.stopAll();
  });

  it('joins a task start that arrives before its Agent tool block', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'fan out' });
    const query = sdk.latest();
    query.emit(started());
    query.emit(spawn());
    query.emit(toolResult());
    await barrier(query, recorder, 'barrier');
    expect(recorder.ofType('item.completed').filter((event) => event.item.id === 'call-1')).toEqual(
      []
    );
    query.emit(notified('completed'));
    const done = await recorder.waitFor(
      'item.completed',
      (event) => event.item.id === 'call-1',
      1_000
    );
    expect(done.item).toMatchObject({ type: 'subagent', status: 'completed' });
    await adapter.stopAll();
  });

  it('keeps an outcome that arrives before the Agent tool block, and settles the child once', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'fan out' });
    const query = sdk.latest();
    query.emit(started());
    query.emit(notified('stopped'));
    query.emit(spawn());
    query.emit(toolResult());
    await barrier(query, recorder, 'barrier');
    const settled = recorder.ofType('item.completed').filter((event) => event.item.id === 'call-1');
    expect(settled.map((event) => event.item.status)).toEqual(['declined']);
    expect(adapter.hasBackgroundWork(SESSION)).toBe(false);
    await adapter.stopAll();
  });

  it("keeps a subagent's own tool calls off the parent's activity", async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'fan out' });
    const query = sdk.latest();
    query.emit(spawn());
    query.emit(started());
    query.emit({
      ...assistantMessage('inside-child', [
        { type: 'tool_use', id: 'child-bash', name: 'Bash', input: { command: 'sleep 100' } },
      ]),
      parent_tool_use_id: 'call-1',
    });
    await barrier(query, recorder, 'barrier');
    const ids = recorder.ofType('item.started').map((event) => event.item.id);
    expect(ids).toContain('call-1');
    expect(ids).not.toContain('child-bash');
    await adapter.stopAll();
  });

  it('fails a background launch the CLI refused, without waiting for a task', async () => {
    const { sdk, adapter, recorder } = await startSession();
    await adapter.sendTurn({ sessionId: SESSION, turnId: 'turn-1', text: 'fan out' });
    sdk.latest().emit(spawn());
    sdk.latest().emit(toolResult('call-1', true));
    const done = await recorder.waitFor(
      'item.completed',
      (event) => event.item.id === 'call-1',
      1_000
    );
    expect(done.item.status).toBe('failed');
    expect(adapter.hasBackgroundWork(SESSION)).toBe(false);
    await adapter.stopAll();
  });
});

describe('ClaudeAdapter attachments', () => {
  it('refuses attachments with paths outside the workspace or path traversal', async () => {
    const { adapter } = await startSession();
    await expect(
      adapter.sendTurn({
        sessionId: SESSION,
        turnId: 'turn-1',
        text: 'look',
        attachments: [{ path: '/etc/passwd', mimeType: 'image/png' }],
      })
    ).rejects.toBeInstanceOf(ProviderSessionError);

    await expect(
      adapter.sendTurn({
        sessionId: SESSION,
        turnId: 'turn-1',
        text: 'look',
        attachments: [{ path: '../../../../../etc/shadow', mimeType: 'text/plain' }],
      })
    ).rejects.toBeInstanceOf(ProviderSessionError);

    await expect(
      adapter.sendTurn({
        sessionId: SESSION,
        turnId: 'turn-1',
        text: 'look',
        attachments: [{ path: '/tmp/switch-claude/../outside.txt', mimeType: 'text/plain' }],
      })
    ).rejects.toBeInstanceOf(ProviderSessionError);

    await expect(
      adapter.sendTurn({
        sessionId: SESSION,
        turnId: 'turn-1',
        text: 'look',
        attachments: [{ path: 'invalid\0path.txt', mimeType: 'text/plain' }],
      })
    ).rejects.toBeInstanceOf(ProviderSessionError);

    await adapter.stopAll();
  });

  it('refuses attachments whose symlink target resolves outside the workspace', async () => {
    const tmpDir = await mkdtemp(join(tmpdir(), 'switch-claude-test-'));
    try {
      const symlinkPath = join(tmpDir, 'symlink.png');
      await symlink('/etc/passwd', symlinkPath);

      const sdk = createFakeSdk();
      const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
      await adapter.startSession(startInput({ cwd: tmpDir }));

      await expect(
        adapter.sendTurn({
          sessionId: SESSION,
          turnId: 'turn-1',
          text: 'look',
          attachments: [{ path: symlinkPath, mimeType: 'image/png' }],
        })
      ).rejects.toBeInstanceOf(ProviderSessionError);

      await adapter.stopAll();
    } finally {
      await rm(tmpDir, { recursive: true, force: true });
    }
  });

  it('refuses an attachment that is a symbolic link to nothing', async () => {
    const tmpDir = await mkdtemp(join(tmpdir(), 'switch-claude-test-'));
    try {
      const symlinkPath = join(tmpDir, 'dangling.txt');
      await symlink(join(tmpDir, '..', 'not-there.txt'), symlinkPath);

      const sdk = createFakeSdk();
      const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
      await adapter.startSession(startInput({ cwd: tmpDir }));

      await expect(
        adapter.sendTurn({
          sessionId: SESSION,
          turnId: 'turn-1',
          text: 'look',
          attachments: [{ path: symlinkPath, mimeType: 'text/plain' }],
        })
      ).rejects.toBeInstanceOf(ProviderSessionError);

      await adapter.stopAll();
    } finally {
      await rm(tmpDir, { recursive: true, force: true });
    }
  });

  it('accepts valid relative and absolute attachment paths within workspace', async () => {
    const tmpDir = await mkdtemp(join(tmpdir(), 'switch-claude-test-'));
    try {
      const imageBytes = Buffer.from('fake-png-content');
      await writeFile(join(tmpDir, 'image.png'), imageBytes);
      await writeFile(join(tmpDir, 'notes.txt'), 'hello world');

      const sdk = createFakeSdk();
      const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
      await adapter.startSession(startInput({ cwd: tmpDir }));

      await adapter.sendTurn({
        sessionId: SESSION,
        turnId: 'turn-1',
        text: 'process image',
        attachments: [{ path: 'image.png', mimeType: 'image/png' }],
      });

      const [sentImage] = await sdk.latest().waitForSent(1);
      expect(sentImage?.message.content).toEqual([
        { type: 'text', text: 'process image' },
        {
          type: 'image',
          source: {
            type: 'base64',
            media_type: 'image/png',
            data: imageBytes.toString('base64'),
          },
        },
      ]);

      await adapter.sendTurn({
        sessionId: SESSION,
        turnId: 'turn-2',
        text: 'check file',
        attachments: [{ path: 'notes.txt', mimeType: 'text/plain' }],
      });

      const sentNotes = (await sdk.latest().waitForSent(2))[1];
      expect(sentNotes?.message.content).toEqual([
        { type: 'text', text: 'check file' },
        {
          type: 'text',
          text: `Attached file (text/plain): ${resolve(await realpath(tmpDir), 'notes.txt')}`,
        },
      ]);

      await adapter.stopAll();
    } finally {
      await rm(tmpDir, { recursive: true, force: true });
    }
  });

  it('accepts a file the host staged outside the workspace, and nothing else there', async () => {
    const tmpDir = await mkdtemp(join(tmpdir(), 'switch-claude-test-'));
    try {
      const workspace = join(tmpDir, 'workspace');
      const staged = join(tmpDir, 'session', 'attachments');
      await mkdir(workspace);
      await mkdir(join(staged, 'abc'), { recursive: true });
      await writeFile(join(staged, 'abc', 'plot.txt'), 'staged');
      await writeFile(join(tmpDir, 'session', 'config.json'), '{}');

      const sdk = createFakeSdk();
      const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
      await adapter.startSession(startInput({ cwd: workspace, attachmentRoot: staged }));

      await adapter.sendTurn({
        sessionId: SESSION,
        turnId: 'turn-1',
        text: 'look',
        attachments: [{ path: join(staged, 'abc', 'plot.txt'), mimeType: 'text/plain' }],
      });
      const [sent] = await sdk.latest().waitForSent(1);
      expect(sent?.message.content).toEqual([
        { type: 'text', text: 'look' },
        {
          type: 'text',
          text: `Attached file (text/plain): ${join(await realpath(staged), 'abc', 'plot.txt')}`,
        },
      ]);

      await expect(
        adapter.sendTurn({
          sessionId: SESSION,
          turnId: 'turn-2',
          text: 'look',
          attachments: [{ path: join(tmpDir, 'session', 'config.json'), mimeType: 'text/plain' }],
        })
      ).rejects.toBeInstanceOf(ProviderSessionError);

      await adapter.stopAll();
    } finally {
      await rm(tmpDir, { recursive: true, force: true });
    }
  });

  it('accepts an absolute path spelled through a symbolic link to the workspace', async () => {
    const tmpDir = await mkdtemp(join(tmpdir(), 'switch-claude-test-'));
    try {
      const real = join(tmpDir, 'real');
      const linked = join(tmpDir, 'linked');
      await mkdir(real);
      await symlink(real, linked, 'junction');
      await writeFile(join(real, 'notes.txt'), 'hello');

      const sdk = createFakeSdk();
      const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
      await adapter.startSession(startInput({ cwd: linked }));

      await adapter.sendTurn({
        sessionId: SESSION,
        turnId: 'turn-1',
        text: 'look',
        attachments: [{ path: join(linked, 'notes.txt'), mimeType: 'text/plain' }],
      });
      const [sent] = await sdk.latest().waitForSent(1);
      expect(sent?.message.content).toEqual([
        { type: 'text', text: 'look' },
        {
          type: 'text',
          text: `Attached file (text/plain): ${join(await realpath(real), 'notes.txt')}`,
        },
      ]);

      await adapter.stopAll();
    } finally {
      await rm(tmpDir, { recursive: true, force: true });
    }
  });
});
