import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Origin } from '@switch-console/shared/session-v1';
import { afterEach, describe, expect, it } from 'vitest';
import type { ProviderItem, ProviderRuntimeEvent } from '../events';
import {
  FLIGHT_RECORDER_ENV,
  FLIGHT_RECORDER_FILE,
  FOLLOW_UP_WINDOW_MS,
  FlightRecorder,
  type FlightRecorderEvent,
  isHumanOrigin,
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

const humanOrigin: Origin = {
  surface: 'console',
  actorId: 'user-1',
  roomId: null,
  threadId: null,
  messageId: null,
};

const agentOrigin: Origin = {
  surface: 'slack',
  actorId: 'agent:helper',
  roomId: 'room-1',
  threadId: null,
  messageId: 'm-1',
};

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

function initGitRepo(dir: string): void {
  execFileSync('git', ['init'], { cwd: dir });
  execFileSync('git', ['config', 'user.email', 'test@example.com'], { cwd: dir });
  execFileSync('git', ['config', 'user.name', 'Test'], { cwd: dir });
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

  it('distinguishes human origins from agent and system origins', () => {
    expect(isHumanOrigin(humanOrigin)).toBe(true);
    expect(isHumanOrigin(agentOrigin)).toBe(false);
    expect(isHumanOrigin({ ...humanOrigin, actorId: 'system' })).toBe(false);
    expect(isHumanOrigin({ ...humanOrigin, actorId: 'switch' })).toBe(false);
    expect(isHumanOrigin({ ...humanOrigin, actorId: 'bot:ci' })).toBe(false);
    expect(isHumanOrigin({ ...humanOrigin, actorId: '' })).toBe(false);
    expect(isHumanOrigin({ ...humanOrigin, surface: 'system' })).toBe(false);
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

  it('preserves /ws/ segments inside cwd-relative paths', async () => {
    const dir = await makeTempDir();
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      cwd: dir,
      gitDiffFallback: false,
    });
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'e1',
        type: 'file_change',
        payload: {
          file_path: join(dir, 'src/ws/handler.ts'),
          old_string: 'a',
          new_string: 'b',
        },
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'e2',
        type: 'file_change',
        payload: {
          file_path: join(dir, 'srv/ws/a/ws/b.ts'),
          old_string: 'c',
          new_string: 'd',
        },
      }),
      'ep-1'
    );
    await recorder.flush();
    const edits = (await readEvents(logPath)).filter((e) => e.event_type === 'edit_snapshot');
    expect(edits.map((e) => e.file_path)).toEqual(['src/ws/handler.ts', 'srv/ws/a/ws/b.ts']);
  });

  it('captures honest diff_sha256, real file_sha256, bash_edit_diff, and git_fallback diffs', async () => {
    const dir = await makeTempDir();
    initGitRepo(dir);
    const file = join(dir, 'mod.py');
    await writeFile(file, 'x = 1\n');
    execFileSync('git', ['add', 'mod.py'], { cwd: dir });
    execFileSync('git', ['commit', '-m', 'init'], { cwd: dir });
    await writeFile(file, 'x = 2\n');
    const expectedFileHash = `sha256:${createHash('sha256').update('x = 2\n').digest('hex')}`;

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
        payload: { file_path: join(dir, 'missing.py'), old_string: 'a = 1', new_string: 'a = 2' },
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

    const edits = (await readEvents(logPath)).filter((e) => e.event_type === 'edit_snapshot');
    expect(edits.map((e) => e.diff_source)).toEqual([
      'edit_tool',
      'bash_edit_diff',
      'git_fallback',
    ]);
    expect(edits[0]?.file_sha256).toBeNull();
    expect(edits[0]?.diff_sha256).toMatch(/^sha256:[0-9a-f]{64}$/);
    expect(edits[2]?.file_sha256).toBe(expectedFileHash);
    expect(edits[2]?.unified_diff).toContain('-x = 1');
    expect(edits[2]?.unified_diff).toContain('+x = 2');
  });

  it('does not scrape exit codes from stdout when payload.exitCode is absent', async () => {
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
        id: 'v1',
        type: 'command_execution',
        status: 'completed',
        payload: { command: 'pytest test_cli.py' },
        text: 'PASSED test_cli.py::test_exit — Exit code 2 expected\n',
      }),
      'ep-1'
    );
    await recorder.flush();
    const verifies = (await readEvents(logPath)).filter((e) => e.event_type === 'verify_event');
    expect(verifies).toHaveLength(1);
    expect(verifies[0]).toMatchObject({ exit_code: null, is_error: false, duration_ms: null });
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

  it('matches review findings by hunk line overlap, emits candidate_resolved with real bad_hunk, and defaults severity to unknown', async () => {
    const dir = await makeTempDir();
    initGitRepo(dir);
    await writeFile(join(dir, 'probe.ts'), 'const a = 1;\n');
    execFileSync('git', ['add', 'probe.ts'], { cwd: dir });
    execFileSync('git', ['commit', '-m', 'c1'], { cwd: dir });
    const sha1 = execFileSync('git', ['rev-parse', 'HEAD'], { cwd: dir, encoding: 'utf8' }).trim();

    const warnings: string[] = [];
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      cwd: dir,
      gitDiffFallback: true,
      onWarning: (msg) => warnings.push(msg),
    });

    const reviewText = [
      '```switch-review-findings',
      '{not valid json',
      '```',
      '```switch-review-findings',
      JSON.stringify([
        {
          file_path: 'src/probe.ts',
          line_start: 10,
          line_end: 14,
          invariant: 'Storage GET probes must set retries >= 2.',
          suggested_fix: 'Add retries: 2.',
        },
        {
          file_path: 'src/probe.ts',
          line_start: 100,
          line_end: 104,
          severity: 'low',
          category: 'reliability',
          invariant: 'Unrelated finding far away.',
          suggested_fix: 'Leave open.',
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
    await recorder.flush();

    // Advance HEAD mid-session before resolving the finding
    await writeFile(join(dir, 'probe.ts'), 'const a = 2;\n');
    execFileSync('git', ['add', 'probe.ts'], { cwd: dir });
    execFileSync('git', ['commit', '-m', 'c2'], { cwd: dir });
    const sha2 = execFileSync('git', ['rev-parse', 'HEAD'], { cwd: dir, encoding: 'utf8' }).trim();

    recorder.ingest(
      itemEvent('item.completed', 't2', {
        id: 'edit-1',
        type: 'file_change',
        payload: { file_path: 'src/probe.ts' },
        text: '--- a/src/probe.ts\n+++ b/src/probe.ts\n@@ -11,1 +11,1 @@\n-  op: "GET",\n+  op: "GET", retries: 2,',
      }),
      'ep-1'
    );
    await recorder.flush();

    expect(warnings.some((w) => w.includes('invalid JSON'))).toBe(true);
    const events = await readEvents(logPath);
    const findings = events.filter((e) => e.event_type === 'review_finding');
    expect(findings).toHaveLength(2);
    expect(findings[0]).toMatchObject({
      severity: 'unknown',
      category: 'unknown',
      git_head_sha: sha1,
    });
    const resolved = events.filter((e) => e.event_type === 'finding_resolved');
    expect(resolved).toHaveLength(1);
    expect(resolved[0]).toMatchObject({
      finding_id: findings[0]?.finding_id,
      status: 'candidate_resolved',
      resolved_turn_id: 't2',
      resolved_commit_sha: sha2,
      bad_hunk: '  op: "GET",',
    });
    expect(parseSwitchReviewFindings('```switch-review-findings\n{}\n```')).toEqual([]);
  });

  it('filters non-human origins, clears edits after one follow-up, and respects FOLLOW_UP_WINDOW_MS', async () => {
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
        id: 'edit-1',
        type: 'file_change',
        payload: { file_path: 'a.ts', old_string: '1', new_string: '2' },
      }),
      'ep-1'
    );
    // Agent message clears preceding edits and must not log
    recorder.recordHumanIntervention({
      turnId: 't2',
      kind: 'follow_up_after_edit',
      userText: 'from agent',
      origin: agentOrigin,
      ts: '2026-12-28T17:01:00Z',
    });
    // Human follow-up right after agent message sees no unconsumed edits
    recorder.recordHumanIntervention({
      turnId: 't3',
      kind: 'follow_up_after_edit',
      userText: 'unrelated later',
      origin: humanOrigin,
      ts: '2026-12-28T17:02:00Z',
    });

    // Fresh edit followed by human follow-up logs once, next human message does not
    recorder.ingest(
      itemEvent('item.completed', 't4', {
        id: 'edit-2',
        type: 'file_change',
        payload: { file_path: 'b.ts', old_string: '1', new_string: '2' },
      }),
      'ep-1'
    );
    recorder.recordHumanIntervention({
      turnId: 't5',
      kind: 'follow_up_after_edit',
      userText: 'actual follow-up',
      origin: humanOrigin,
      ts: '2026-12-28T17:03:00Z',
    });
    recorder.recordHumanIntervention({
      turnId: 't6',
      kind: 'follow_up_after_edit',
      userText: 'second prompt without edit',
      origin: humanOrigin,
      ts: '2026-12-28T17:04:00Z',
    });

    // Edit followed by human message past FOLLOW_UP_WINDOW_MS is ignored
    recorder.ingest(
      itemEvent('item.completed', 't7', {
        id: 'edit-3',
        type: 'file_change',
        payload: { file_path: 'c.ts', old_string: '1', new_string: '2' },
      }),
      'ep-1'
    );
    const lateTs = new Date(
      Date.parse('2026-12-28T17:00:00Z') + FOLLOW_UP_WINDOW_MS + 1000
    ).toISOString();
    recorder.recordHumanIntervention({
      turnId: 't8',
      kind: 'follow_up_after_edit',
      userText: 'hours later',
      origin: humanOrigin,
      ts: lateTs,
    });
    recorder.recordHumanIntervention({
      turnId: 't9',
      kind: 'steer',
      userText: 'live steer',
      origin: humanOrigin,
      ts: lateTs,
    });
    await recorder.flush();

    const humans = (await readEvents(logPath)).filter((e) => e.event_type === 'human_intervention');
    expect(
      humans.map((h) => ({ turn: h.turn_id, kind: h.kind, edits: h.preceding_edit_ids }))
    ).toEqual([
      { turn: 't5', kind: 'follow_up_after_edit', edits: ['edit-2'] },
      { turn: 't9', kind: 'steer', edits: [] },
    ]);
  });

  it('captures epoch synchronously so a concurrent resetEpoch cannot restamp queued edits', async () => {
    const dir = await makeTempDir();
    initGitRepo(dir);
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
        id: 'e-race',
        type: 'file_change',
        payload: { Path: file },
      }),
      'ep-1'
    );
    // Immediately start a new epoch while git diff fallback for ep-1 is queued
    recorder.ingest(
      itemEvent('item.started', 't2', { id: 'next-item', type: 'command_execution' }),
      'ep-2'
    );
    await recorder.flush();

    const edits = (await readEvents(logPath)).filter((e) => e.event_type === 'edit_snapshot');
    expect(edits).toHaveLength(1);
    expect(edits[0]?.epoch).toBe('ep-1');
  });

  it('warns once and drops evicted in-flight item completions rather than fabricating values', async () => {
    const dir = await makeTempDir();
    const warnings: string[] = [];
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      gitDiffFallback: false,
      onWarning: (msg) => warnings.push(msg),
    });

    for (let i = 0; i <= 500; i += 1) {
      recorder.ingest(
        itemEvent('item.started', 't1', {
          id: `cmd-${i}`,
          type: 'command_execution',
          payload: { command: `echo ${i}` },
        }),
        'ep-1'
      );
    }
    // cmd-0 was evicted; its completion must be skipped rather than fabricated
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'cmd-0',
        type: 'command_execution',
        title: 'fallback title',
      }),
      'ep-1'
    );
    await recorder.flush();

    expect(warnings.filter((w) => w.includes('in-flight item buffer exceeded'))).toHaveLength(1);
    const verifies = (await readEvents(logPath)).filter((e) => e.event_type === 'verify_event');
    expect(verifies).toHaveLength(0);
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
