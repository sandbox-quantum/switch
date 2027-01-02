import { describe, expect, it } from 'vitest';
import { mapCodexChildren, mapCodexItem } from './item-mapping';
import type { CodexThreadItem } from './protocol';

describe('mapCodexItem', () => {
  it('maps a command execution with its own status and output', () => {
    const item = mapCodexItem(
      {
        type: 'commandExecution',
        id: 'exec-1',
        command: '/bin/zsh -lc "echo hi"',
        cwd: '/w',
        status: 'declined',
        aggregatedOutput: 'hi\n',
        exitCode: null,
      },
      'completed'
    );
    expect(item).toMatchObject({
      type: 'command_execution',
      status: 'declined',
      title: '/bin/zsh -lc "echo hi"',
      text: 'hi\n',
    });
  });

  it('names a file change after the paths it touches', () => {
    const item = mapCodexItem(
      {
        type: 'fileChange',
        id: 'patch-1',
        status: 'completed',
        changes: [{ path: 'a.txt', kind: 'add', diff: '+a' }],
      },
      'completed'
    );
    expect(item).toMatchObject({ type: 'file_change', title: 'a.txt', status: 'completed' });
  });

  it('separates delegation calls from child lifecycle activity', () => {
    const collab = mapCodexItem(
      {
        type: 'collabAgentToolCall',
        id: 'call-1',
        tool: 'spawnAgent',
        status: 'inProgress',
        senderThreadId: 'parent',
        receiverThreadIds: ['child'],
        prompt: 'read the readme',
      },
      'started'
    );
    expect(collab).toMatchObject({ type: 'tool_call', status: 'in_progress', title: 'spawnAgent' });

    const activity = mapCodexItem(
      {
        type: 'subAgentActivity',
        id: 'act-1',
        kind: 'started',
        agentThreadId: 'child',
        agentPath: '/root/read_readme',
      },
      'completed'
    );
    expect(activity).toMatchObject({
      type: 'subagent',
      status: 'in_progress',
      nativeChildId: 'child',
      title: '/root/read_readme',
    });
  });

  it('takes status from the lifecycle for items that carry none', () => {
    const started = mapCodexItem(
      { type: 'agentMessage', id: 'msg-1', text: 'hello\nworld', phase: 'final_answer' },
      'started'
    );
    expect(started).toMatchObject({
      type: 'assistant_message',
      status: 'in_progress',
      title: 'hello',
      text: 'hello\nworld',
    });
  });

  it('falls back to tool_call for an item type it does not know', () => {
    const unknown = { type: 'imageGeneration', id: 'img-1' } as unknown as CodexThreadItem;
    expect(mapCodexItem(unknown, 'started')).toMatchObject({
      type: 'tool_call',
      id: 'img-1',
      title: 'imageGeneration',
    });
  });

  it('maps an mcp tool call to its qualified name', () => {
    expect(
      mapCodexItem(
        {
          type: 'mcpToolCall',
          id: 'mcp-1',
          server: 'switch',
          tool: 'post_message',
          status: 'completed',
          error: null,
        },
        'completed'
      )
    ).toMatchObject({
      type: 'mcp_tool_call',
      title: 'switch.post_message',
      toolName: 'post_message',
    });
  });

  it('extracts room_id only for switch MCP server calls', () => {
    const switchCall = mapCodexItem(
      {
        type: 'mcpToolCall',
        id: 'mcp-switch',
        server: 'switch',
        tool: 'post_message',
        arguments: { room_id: 'room-b', body: 'hi' },
        status: 'completed',
        error: null,
      },
      'completed'
    );
    expect(switchCall.payload).toEqual({ server: 'switch', room_id: 'room-b' });

    const slackCall = mapCodexItem(
      {
        type: 'mcpToolCall',
        id: 'mcp-slack',
        server: 'slack',
        tool: 'post_message',
        arguments: { room_id: 'C123', body: 'hi' },
        status: 'completed',
        error: null,
      },
      'completed'
    );
    expect(slackCall.payload).toEqual({ server: 'slack' });
  });

  it('includes the skill name and optional path for read_skill MCP tool calls', () => {
    expect(
      mapCodexItem(
        {
          type: 'mcpToolCall',
          id: 'mcp-2',
          server: 'switch',
          tool: 'read_skill',
          arguments: { name: 'sandbox-canary' },
          status: 'completed',
          error: null,
        },
        'completed'
      )
    ).toMatchObject({
      type: 'mcp_tool_call',
      title: 'read_skill: sandbox-canary',
      toolName: 'read_skill',
    });

    expect(
      mapCodexItem(
        {
          type: 'mcpToolCall',
          id: 'mcp-3',
          server: 'switch',
          tool: 'read_skill',
          arguments: { name: 'sandbox-canary', path: 'notes/extra.md' },
          status: 'completed',
          error: null,
        },
        'completed'
      )
    ).toMatchObject({
      type: 'mcp_tool_call',
      title: 'read_skill: sandbox-canary/notes/extra.md',
      toolName: 'read_skill',
    });
  });
});

it('uses individual child states rather than the outcome of spawn or wait', () => {
  const children = mapCodexChildren({
    type: 'collabAgentToolCall',
    id: 'wait',
    tool: 'wait',
    status: 'completed',
    senderThreadId: 'parent',
    receiverThreadIds: ['a', 'b', 'c'],
    prompt: null,
    agentsStates: {
      a: { status: 'running' },
      b: { status: 'completed' },
      c: { status: 'errored' },
      d: { status: 'interrupted' },
    },
  });
  expect(children.map((item) => [item.nativeChildId, item.status])).toEqual([
    ['a', 'in_progress'],
    ['b', 'completed'],
    ['c', 'failed'],
    ['d', 'declined'],
  ]);
  expect(children.every((item) => item.type === 'subagent' && item.text === undefined)).toBe(true);
});

it('reads a child Codex interrupted as stopped, not failed', () => {
  const activity = mapCodexItem(
    {
      type: 'subAgentActivity',
      id: 'act-2',
      kind: 'interrupted',
      agentThreadId: 'child',
      agentPath: '/root/read_readme',
    },
    'completed'
  );
  expect(activity).toMatchObject({ type: 'subagent', status: 'declined' });
});
