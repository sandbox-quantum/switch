import { execFileSync } from 'node:child_process';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import type { ProviderItem, ProviderRuntimeEvent } from '../events';
import {
  FLIGHT_RECORDER_ENV,
  FLIGHT_RECORDER_FILE,
  FlightRecorder,
  type FlightRecorderEvent,
  parseSwitchReviewFindings,
  resolveFlightRecorderOptions,
} from './flight-recorder';
import { Redactions } from './redaction';

const tempDirs: string[] = [];

async function makeTempDir(): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), 'switch-fr-test-'));
  tempDirs.push(dir);
  return dir;
}

afterEach(async () => {
  await Promise.all(tempDirs.splice(0).map((d) => rm(d, { recursive: true, force: true })));
});

const base = {
  eventId: 'e1',
  provider: 'claude',
  sessionId: 'sess-1',
  createdAt: '2026-12-28T17:00:00Z',
} as const;

function itemEvent(
  type: 'item.started' | 'item.updated' | 'item.completed',
  turnId: string,
  item: Partial<ProviderItem> & { id: string },
  raw?: { source: string; payload: unknown }
): ProviderRuntimeEvent {
  return {
    ...base,
    type,
    turnId,
    ...(raw ? { raw } : {}),
    item: {
      type: 'tool_call',
      status: type === 'item.completed' ? 'completed' : 'in_progress',
      title: '',
      ...item,
    },
  };
}

async function readEvents(path: string): Promise<FlightRecorderEvent[]> {
  const text = await readFile(path, 'utf8');
  return text
    .split('\n')
    .filter(Boolean)
    .map((line) => JSON.parse(line) as FlightRecorderEvent);
}

describe('FlightRecorder', () => {
  it('resolves opt-in options from config and env var', async () => {
    const dir = await makeTempDir();
    expect(resolveFlightRecorderOptions(dir, undefined, {})).toBeNull();
    expect(
      resolveFlightRecorderOptions(dir, { enabled: false }, { [FLIGHT_RECORDER_ENV]: '1' })
    ).toBeNull();
    expect(
      resolveFlightRecorderOptions(dir, undefined, { [FLIGHT_RECORDER_ENV]: 'true' })?.path
    ).toBe(join(dir, FLIGHT_RECORDER_FILE));
    expect(resolveFlightRecorderOptions(dir, { enabled: true })?.path).toBe(
      join(dir, FLIGHT_RECORDER_FILE)
    );
  });

  it('scrubs explicit Redactions tokens and GitHub token shapes before writing', async () => {
    const dir = await makeTempDir();
    const path = join(dir, FLIGHT_RECORDER_FILE);
    const redactions = new Redactions();
    redactions.add('super-secret-value-123');
    const recorder = new FlightRecorder({
      path,
      sessionId: 'sess-1',
      provider: 'claude',
      redactions,
      gitDiffFallback: false,
    });
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'c1',
        type: 'command_execution',
        payload: { command: 'echo super-secret-value-123', exitCode: 0 },
        text: 'token ghp_abcdefghijklmnopqrstuv123456',
      }),
      'ep-1'
    );
    await recorder.flush();
    const raw = await readFile(path, 'utf8');
    expect(raw).not.toContain('super-secret-value-123');
    expect(raw).not.toContain('ghp_abcdefghijklmnopqrstuv123456');
    expect(raw).toContain('[REDACTED]');
  });

  it('captures edit_tool, bash_edit_diff, and real git_fallback diffs', async () => {
    const dir = await makeTempDir();
    execFileSync('git', ['init'], { cwd: dir });
    execFileSync('git', ['config', 'user.email', 'test@example.com'], { cwd: dir });
    execFileSync('git', ['config', 'user.name', 'Test'], { cwd: dir });
    const file = join(dir, 'mod.py');
    await writeFile(file, 'x = 1\n');
    execFileSync('git', ['add', 'mod.py'], { cwd: dir });
    execFileSync('git', ['commit', '-m', 'init'], { cwd: dir });
    await writeFile(file, 'x = 2\n');

    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      cwd: dir,
      gitDiffFallback: true,
    });
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'e-tool',
        type: 'file_change',
        payload: { file_path: join(dir, 'a.py'), old_string: 'a = 1', new_string: 'a = 2' },
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent(
        'item.completed',
        't1',
        {
          id: 'e-bash',
          type: 'command_execution',
          payload: { command: 'python3 patch.py', exitCode: 0 },
          text: 'patched',
        },
        {
          source: 'claude',
          payload: {
            tool_use_result: {
              bashEditDiff: {
                files: [
                  {
                    filePath: join(dir, 'b.py'),
                    hunks: [
                      {
                        oldStart: 1,
                        oldLines: 1,
                        newStart: 1,
                        newLines: 1,
                        lines: ['-b=1', '+b=2'],
                      },
                    ],
                  },
                ],
              },
            },
          },
        }
      ),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'e-git',
        type: 'file_change',
        payload: { Path: file },
      }),
      'ep-1'
    );
    await recorder.flush();

    const events = await readEvents(logPath);
    const edits = events.filter((e) => e.event_type === 'edit_snapshot');
    expect(edits.map((e) => e.diff_source)).toEqual([
      'edit_tool',
      'bash_edit_diff',
      'git_fallback',
    ]);
    expect(edits[2]?.unified_diff).toContain('-x = 1');
    expect(edits[2]?.unified_diff).toContain('+x = 2');
  });

  it('captures verify_event, code_mode_event (exec & shadow inline), and mcp_tool_event', async () => {
    const dir = await makeTempDir();
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      gitDiffFallback: false,
    });

    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'b-inline',
        type: 'command_execution',
        payload: { command: "python3 - <<'EOF'\nprint('hi')\nEOF", exitCode: 0 },
        text: 'hi\n',
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'cm-fail',
        type: 'mcp_tool_call',
        tool: 'mcp__fondue__code_mode_exec',
        payload: { code: 'github.list_issues(page=1)', language: 'python' },
        text: JSON.stringify({
          blocked: false,
          decision: 'allow',
          exit_code: 1,
          stderr: 'TypeError: bad kwarg',
        }),
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'cm-deny',
        type: 'mcp_tool_call',
        tool: 'mcp__fondue__code_mode_exec',
        payload: { code: 'import os; os.system("id")' },
        text: JSON.stringify({ blocked: true, decision: 'deny', ast_risk_flags: ['ForbiddenOp'] }),
      }),
      'ep-1'
    );
    await recorder.flush();

    const events = await readEvents(logPath);
    const codeEvents = events.filter((e) => e.event_type === 'code_mode_event');
    expect(codeEvents).toHaveLength(3);
    expect(codeEvents[0]).toMatchObject({
      source: 'bash_inline_script',
      guard_decision: 'shadow',
      language: 'python',
    });
    expect(codeEvents[1]).toMatchObject({
      source: 'code_mode_exec',
      guard_decision: 'allow',
      exit_code: 1,
    });
    expect(codeEvents[2]).toMatchObject({
      source: 'code_mode_exec',
      guard_decision: 'deny',
      ast_risk_flags: ['ForbiddenOp'],
    });
    const mcpEvents = events.filter((e) => e.event_type === 'mcp_tool_event');
    expect(mcpEvents).toHaveLength(2);
    expect(mcpEvents[0]?.mcp_server).toBe('fondue');
    expect(mcpEvents[0]?.arg_bytes).toBeGreaterThan(0);
  });

  it('records human interventions, parses streamed code-review findings, and auto-corroborates fixes', async () => {
    const dir = await makeTempDir();
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      gitDiffFallback: false,
    });

    // follow_up_after_edit ignored before any edit exists
    recorder.recordHumanIntervention({
      turnId: 't0',
      kind: 'follow_up_after_edit',
      userText: 'initial prompt',
    });

    const reviewText = [
      'Looks mostly good. One issue:',
      '```switch-review-findings',
      JSON.stringify([
        {
          file_path: 'src/probe.ts',
          line_start: 10,
          line_end: 14,
          severity: 'high',
          category: 'reliability',
          invariant: 'Storage GET probes must set retries >= 2.',
          suggested_fix: 'Add retries: 2.',
        },
      ]),
      '```',
    ].join('\n');

    recorder.ingest(
      { ...base, type: 'content.delta', turnId: 't1', itemId: 'msg-1', delta: reviewText },
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', { id: 'msg-1', type: 'assistant_message' }),
      'ep-1'
    );

    // Subsequent edit touching src/probe.ts promotes finding to accepted
    recorder.ingest(
      itemEvent('item.completed', 't2', {
        id: 'edit-1',
        type: 'file_change',
        payload: {
          file_path: 'src/probe.ts',
          old_string: 'op: "GET"',
          new_string: 'op: "GET", retries: 2',
        },
      }),
      'ep-1'
    );
    recorder.recordHumanIntervention({
      turnId: 't2',
      kind: 'steer',
      userText: 'also update tests',
    });
    recorder.recordHumanIntervention({
      turnId: 't3',
      kind: 'follow_up_after_edit',
      userText: 'good catch',
    });
    recorder.ingest(
      {
        ...base,
        type: 'request.opened',
        turnId: 't3',
        requestId: 'req-1',
        requestType: 'command_execution_approval',
        title: 'Run rm',
        detail: 'rm -rf tmp',
        options: [],
      },
      'ep-1'
    );
    recorder.ingest(
      { ...base, type: 'request.resolved', requestId: 'req-1', decision: 'decline' },
      'ep-1'
    );
    await recorder.flush();

    expect(parseSwitchReviewFindings(reviewText)).toHaveLength(1);
    const events = await readEvents(logPath);
    expect(events.filter((e) => e.event_type === 'review_finding')).toHaveLength(1);
    const resolved = events.filter((e) => e.event_type === 'finding_resolved');
    expect(resolved).toHaveLength(1);
    expect(resolved[0]).toMatchObject({
      status: 'accepted',
      resolved_turn_id: 't2',
      fix_edit_ids: ['edit-1'],
    });
    const humans = events.filter((e) => e.event_type === 'human_intervention');
    expect(humans.map((h) => h.kind)).toEqual([
      'steer',
      'follow_up_after_edit',
      'approval_decline',
    ]);
  });

  it('rotates the log file once maxBytes is reached', async () => {
    const dir = await makeTempDir();
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      maxBytes: 256,
      gitDiffFallback: false,
    });
    for (let i = 0; i < 6; i += 1) {
      recorder.ingest(
        itemEvent('item.completed', 't1', {
          id: `c-${i}`,
          type: 'command_execution',
          payload: { command: `echo ${'x'.repeat(80)}`, exitCode: 0 },
          text: 'ok',
        }),
        'ep-1'
      );
    }
    await recorder.flush();
    const rotated = await readFile(`${logPath}.1`, 'utf8');
    expect(rotated.length).toBeGreaterThan(0);
  });
});
