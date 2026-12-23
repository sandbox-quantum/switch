import type { Item } from '@switch-console/shared/session-v1';
import type { ToolDetail } from '@switch-console/switch-client/contracts/reasoning';
import { presentTool, shortPath } from '@switch-console/switch-client/model/tool-presentation';
import { describe, expect, it } from 'vitest';

function item(title: string, status: Item['status'] = 'completed'): Item {
  return {
    itemId: '["turn","t1"]',
    turnId: 'turn',
    revision: 1,
    kind: 'tool-activity',
    status,
    title,
    text: '',
    attachments: [],
    origin: null,
  };
}

function detail(extra: Partial<ToolDetail>): ToolDetail {
  return {
    itemId: '["turn","t1"]',
    type: 'tool_call',
    toolName: null,
    input: null,
    output: null,
    truncated: false,
    exitCode: null,
    ...extra,
  };
}

describe('presentTool', () => {
  it('shows a command with its output and a failing exit code', () => {
    const shown = presentTool(
      item('ls -la'),
      detail({
        type: 'command_execution',
        toolName: 'Bash',
        input: { command: 'ls -la' },
        output: 'total 0',
        exitCode: 2,
      })
    );
    expect(shown).toMatchObject({ kind: 'shell', verb: 'Ran', subject: 'ls -la', code: true });
    expect(shown.details).toEqual({
      kind: 'command',
      command: 'ls -la',
      output: 'total 0',
      exitCode: 2,
    });
    expect(presentTool(item('ls -la', 'in-progress'), detail({ toolName: 'Bash' })).verb).toBe(
      'Running'
    );
  });

  it('names the file a read opened and shows what it read', () => {
    const shown = presentTool(
      item('Read'),
      detail({ toolName: 'Read', input: { file_path: '/repo/src/store.ts' }, output: '1\tx' })
    );
    expect(shown).toMatchObject({ kind: 'read', verb: 'Read', subject: '/repo/src/store.ts' });
    expect(shown.details).toEqual({ kind: 'read', path: '/repo/src/store.ts', output: '1\tx' });
  });

  it('shows an edit as a diff of what it replaced, and a write as all added', () => {
    const edit = presentTool(
      item('Edit /a.ts'),
      detail({
        type: 'file_change',
        toolName: 'Edit',
        input: { file_path: '/a.ts', old_string: 'one', new_string: 'two\nthree' },
      })
    );
    expect(edit).toMatchObject({ kind: 'edit', verb: 'Edited', subject: '/a.ts' });
    expect(edit.details).toEqual({
      kind: 'diff',
      path: '/a.ts',
      lines: [
        { sign: '-', text: 'one' },
        { sign: '+', text: 'two' },
        { sign: '+', text: 'three' },
      ],
    });
    const write = presentTool(
      item('Write /b.ts'),
      detail({
        type: 'file_change',
        toolName: 'Write',
        input: { file_path: '/b.ts', content: 'x' },
      })
    );
    expect(write.verb).toBe('Wrote');
    expect(write.details).toMatchObject({ lines: [{ sign: '+', text: 'x' }] });
  });

  it('reads a Codex file change from its unified diff', () => {
    const shown = presentTool(
      item('src/a.ts'),
      detail({ type: 'file_change', input: { changes: [] }, output: '--- a\n+++ b\n-old\n+new' })
    );
    expect(shown.subject).toBe('src/a.ts');
    expect(shown.details).toMatchObject({
      lines: [
        { sign: ' ', text: '--- a' },
        { sign: ' ', text: '+++ b' },
        { sign: '-', text: 'old' },
        { sign: '+', text: 'new' },
      ],
    });
  });

  it('shows what a search looked for and what it found', () => {
    const shown = presentTool(
      item('Grep'),
      detail({ toolName: 'Grep', input: { pattern: 'TODO', path: 'src' }, output: 'a.ts\nb.ts' })
    );
    expect(shown).toMatchObject({ kind: 'search', verb: 'Searched for', subject: 'TODO' });
    expect(shown.details).toEqual({
      kind: 'search',
      query: 'TODO',
      scope: 'src',
      output: 'a.ts\nb.ts',
    });
  });

  it('falls back to the raw input for a tool it does not know', () => {
    const shown = presentTool(
      item('mcp__linear__get_issue'),
      detail({ toolName: 'mcp__linear__get_issue', input: { id: 'X-1' } })
    );
    expect(shown).toMatchObject({ kind: 'mcp', verb: 'linear: get issue' });
    expect(shown.details).toEqual({ kind: 'generic', input: '{\n  "id": "X-1"\n}', output: null });
  });

  it('labels from the title alone, and opens to nothing, without details', () => {
    expect(presentTool(item('Edit /a.ts'), null)).toMatchObject({
      kind: 'edit',
      verb: 'Edited',
      subject: '/a.ts',
      details: null,
    });
    expect(presentTool(item('Read'), null)).toMatchObject({
      kind: 'read',
      verb: 'Read a file',
      subject: null,
      details: null,
    });
    expect(presentTool(item('mcp__switch__post_message'), null)).toMatchObject({
      kind: 'switch',
      verb: 'Posted to the room',
      details: null,
    });
    expect(presentTool(item('ToolSearch'), null)).toMatchObject({
      kind: 'other',
      verb: 'ToolSearch',
      details: null,
    });
  });
});

describe('presentTool on a call whose input is not known yet', () => {
  it('says what the call is doing, not the name of its tool', () => {
    const labels = (title: string, toolDetail: ToolDetail | null) =>
      (['in-progress', 'completed'] as const).map((status) => {
        const shown = presentTool(item(title, status), toolDetail);
        return [shown.verb, shown.subject, shown.details];
      });

    for (const toolDetail of [null, detail({ type: 'command_execution', toolName: 'Bash' })])
      expect(labels('Bash', toolDetail)).toEqual([
        ['Running a command', null, null],
        ['Ran a command', null, null],
      ]);
    for (const toolDetail of [null, detail({ type: 'file_change', toolName: 'Write' })])
      expect(labels('Write', toolDetail)).toEqual([
        ['Writing a file', null, null],
        ['Wrote a file', null, null],
      ]);
    for (const toolDetail of [null, detail({ type: 'file_change', toolName: 'Edit' })])
      expect(labels('Edit', toolDetail)).toEqual([
        ['Editing a file', null, null],
        ['Edited a file', null, null],
      ]);
    for (const toolDetail of [null, detail({ type: 'subagent', toolName: 'Agent' })])
      expect(labels('Agent', toolDetail)).toEqual([
        ['Running an agent', null, null],
        ['Ran an agent', null, null],
      ]);
  });

  it('opens to why a command that was never written stopped', () => {
    const stopped = {
      ...item('Bash', 'failed'),
      text: 'The agent did not finish writing this call.',
    };
    expect(presentTool(stopped, null)).toMatchObject({
      kind: 'shell',
      verb: 'Ran a command',
      subject: null,
      details: {
        kind: 'generic',
        input: null,
        output: 'The agent did not finish writing this call.',
      },
    });
  });
});

it('reads Codex and OpenCode names for Switch tools as Claude Code ones', () => {
  for (const title of ['switch.post_message', 'switch_post_message'])
    expect(presentTool(item(title), null)).toMatchObject({
      kind: 'switch',
      verb: 'Posted to the room',
    });
  expect(
    presentTool(
      item('switch.read_context'),
      detail({ type: 'mcp_tool_call', toolName: 'read_context' })
    )
  ).toMatchObject({ kind: 'switch', verb: 'Read the room' });
  expect(presentTool(item('switch.list_bridges'), null)).toMatchObject({
    kind: 'switch',
    verb: 'Switch: list bridges',
  });
  expect(presentTool(item('switchboard'), null)).toMatchObject({ kind: 'other' });
});

it('keeps the end of a long path, which is the part a reader looks for', () => {
  expect(shortPath('/Users/me/repo/src/stores/chat.ts')).toBe('…/src/stores/chat.ts');
  expect(shortPath('src/a.ts')).toBe('src/a.ts');
});

describe('presentTool on a custom connector', () => {
  const call = item('mcp__custom-820e3bd1__ask_wiki_question');
  it('names the connector, not its slug', () => {
    expect(presentTool(call, null, 'Deepwiki').verb).toBe('Deepwiki: ask wiki question');
  });
  it('says so when the name is not known, never the hex', () => {
    expect(presentTool(call, null, null).verb).toBe('Custom connector: ask wiki question');
    expect(presentTool(call, null).verb).toBe('Custom connector: ask wiki question');
  });
  it('leaves a built-in connector as it was', () => {
    expect(presentTool(item('mcp__linear__list_issues'), null, 'Deepwiki').verb).toBe(
      'linear: list issues'
    );
  });
});

describe('presentTool on cross-room Switch posts', () => {
  it('labels cross-room post_message, send_targeted_message, and send_attachment from targetRoomId without details', () => {
    const post = {
      ...item('mcp__switch__post_message'),
      roomId: 'room-a',
      targetRoomId: 'room-b',
    };
    expect(presentTool(post, null, null, 'team-updates').verb).toBe(
      'Switch: posted in team-updates'
    );
    expect(presentTool(post, null, null, null).verb).toBe('Switch: posted in another room');
    expect(presentTool({ ...post, status: 'in-progress' }, null, null, 'team-updates').verb).toBe(
      'Switch: posting in team-updates'
    );

    const targeted = {
      ...item('mcp__switch__send_targeted_message'),
      roomId: 'room-a',
      targetRoomId: 'room-b',
    };
    expect(presentTool(targeted, null, null, 'team-updates').verb).toBe(
      'Switch: posted in team-updates'
    );
    expect(presentTool(targeted, null, null, null).verb).toBe('Switch: posted in another room');

    const attachment = {
      ...item('mcp__switch__send_attachment'),
      roomId: 'room-a',
      targetRoomId: 'room-b',
    };
    expect(presentTool(attachment, null, null, 'team-updates').verb).toBe(
      'Switch: sent an attachment to team-updates'
    );
    expect(
      presentTool({ ...attachment, status: 'in-progress' }, null, null, 'team-updates').verb
    ).toBe('Switch: sending an attachment to team-updates');
    expect(presentTool(attachment, null, null, null).verb).toBe(
      'Switch: sent an attachment to another room'
    );
  });

  it('uses failure wording when a cross-room post or attachment fails', () => {
    const failedPost = {
      ...item('mcp__switch__post_message'),
      status: 'failed',
      roomId: 'room-a',
      targetRoomId: 'room-b',
    };
    expect(presentTool(failedPost, null, null, 'team-updates').verb).toBe(
      "Switch: couldn't post in team-updates"
    );
    expect(presentTool(failedPost, null, null, null).verb).toBe(
      "Switch: couldn't post in another room"
    );

    const failedAttachment = {
      ...item('mcp__switch__send_attachment'),
      status: 'failed',
      roomId: 'room-a',
      targetRoomId: 'room-b',
    };
    expect(presentTool(failedAttachment, null, null, 'team-updates').verb).toBe(
      "Switch: couldn't send an attachment to team-updates"
    );
    expect(presentTool(failedAttachment, null, null, null).verb).toBe(
      "Switch: couldn't send an attachment to another room"
    );

    // Failed cross-room call whose target room was redacted to "" by Core (non-member/unknown).
    const failedRedactedPost = {
      ...item('mcp__switch__post_message'),
      status: 'failed',
      roomId: 'room-a',
      targetRoomId: '',
    };
    expect(presentTool(failedRedactedPost, null, null, null).verb).toBe(
      "Switch: couldn't post in another room"
    );
    const failedRedactedAttachment = {
      ...item('mcp__switch__send_attachment'),
      status: 'failed',
      roomId: 'room-a',
      targetRoomId: '',
    };
    expect(presentTool(failedRedactedAttachment, null, null, null).verb).toBe(
      "Switch: couldn't send an attachment to another room"
    );
  });

  it('matches Switch tool names across every host prefix shape', () => {
    const shapes = [
      'mcp__switch__post_message',
      'switch.post_message',
      'switch_post_message',
      'mcp_switch_post_message',
      'Run mcp_switch_post_message',
      'mcp__editor_switch_91b2f41f__post_message',
      'mcp__editor_switch_91b2f41f__post_message: hi',
    ];
    for (const title of shapes) {
      const post = {
        ...item(title),
        roomId: 'room-a',
        targetRoomId: 'room-b',
      };
      expect(presentTool(post, null, null, 'team-updates').verb, title).toBe(
        'Switch: posted in team-updates'
      );
    }
  });

  it('keeps in-room posts, text-only JSON, and unknown-room turns unchanged', () => {
    const sameRoom = {
      ...item('mcp__switch__post_message'),
      roomId: 'room-a',
      targetRoomId: 'room-a',
    };
    expect(presentTool(sameRoom, null, null, 'room-a-name').verb).toBe('Posted to the room');

    const textOnly = {
      ...item('mcp__switch__post_message'),
      roomId: 'room-a',
      text: '{"event_id":"e1","room_id":"room-b"}',
    };
    expect(presentTool(textOnly, null, null, 'team-updates').verb).toBe('Posted to the room');

    const unknownOrigin = {
      ...item('mcp__switch__post_message'),
      roomId: null,
      targetRoomId: 'room-b',
    };
    expect(presentTool(unknownOrigin, null, null, 'team-updates').verb).toBe('Posted to the room');

    const sameAttachment = {
      ...item('mcp__switch__send_attachment'),
      roomId: 'room-a',
      targetRoomId: 'room-a',
    };
    expect(presentTool(sameAttachment, null, null, 'room-a-name').verb).toBe('Sent an attachment');
  });
});
