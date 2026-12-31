import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdtemp, mkdir, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import type { Origin } from '@switch-console/shared/session-v1';
import { afterEach, describe, expect, it } from 'vitest';
import type { ProviderItem, ProviderRuntimeEvent } from '../events';
import {
  FLIGHT_RECORDER_ENV,
  FLIGHT_RECORDER_FILE,
  FLIGHT_RECORDER_SCHEMA_VERSION,
  FOLLOW_UP_WINDOW_MS,
  FlightRecorder,
  type FlightRecorderEvent,
  classifyHumanIntervention,
  detectFileLanguage,
  detectGitPublishAction,
  detectGitPublishActions,
  extractPullRequestUrl,
  isHumanOrigin,
  normalizeGitRemoteUrl,
  parseGitCommitOutput,
  parseSwitchReviewFindings,
  resolveFlightRecorderOptions,
  scrubFlightRecorderSecrets,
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
    // Agent message is ignored and must not clear pending edits
    recorder.recordHumanIntervention({
      turnId: 't2',
      kind: 'follow_up_after_edit',
      userText: 'from agent',
      origin: agentOrigin,
      ts: '2026-12-28T17:01:00Z',
    });
    // Human follow-up right after agent message still sees edit-1
    recorder.recordHumanIntervention({
      turnId: 't3',
      kind: 'follow_up_after_edit',
      userText: 'actual follow-up after agent noise',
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
      { turn: 't3', kind: 'follow_up_after_edit', edits: ['edit-1'] },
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

  it('rotates the log file once maxBytes is reached and warns when overwriting .1', async () => {
    const dir = await makeTempDir();
    const warnings: string[] = [];
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      maxBytes: 256,
      gitDiffFallback: false,
      onWarning: (msg) => warnings.push(msg),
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
    expect(warnings.filter((w) => w.includes('overwrote existing .1 archive'))).toHaveLength(1);
  });

  it('parses real switch-review-findings output from .claude/skills/code-review/SKILL.md', async () => {
    const skillPath = resolve(
      import.meta.dirname,
      '../../../../..',
      '.claude/skills/code-review/SKILL.md'
    );
    const skillText = await readFile(skillPath, 'utf8');
    const findings = parseSwitchReviewFindings(skillText);
    expect(findings.length).toBeGreaterThanOrEqual(2);
    for (const finding of findings) {
      expect(finding.file_path.length).toBeGreaterThan(0);
      expect(finding.invariant.length).toBeGreaterThan(0);
      expect(finding.severity).not.toBe('unknown');
      expect(finding.category).not.toBe('unknown');
    }
  });

  it('isolates Edit hunks from unrelated uncommitted edits, labels git_fallback cumulative, and honors structuredPatch', async () => {
    const dir = await makeTempDir();
    initGitRepo(dir);
    const file = join(dir, 'service.py');
    const baseLines = Array.from({ length: 40 }, (_, i) => `val_${i + 1} = ${i + 1}`);
    baseLines[29] = 'dup = 0';
    baseLines[31] = 'dup = 0';
    await writeFile(file, `${baseLines.join('\n')}\n`);
    execFileSync('git', ['add', 'service.py'], { cwd: dir });
    execFileSync('git', ['commit', '-m', 'init'], { cwd: dir });

    // Unrelated uncommitted edit at line 2 + Edit-tool edit at line 20
    const editedLines = [...baseLines];
    editedLines[1] = 'val_2 = 999';
    editedLines[19] = 'val_20 = 200';
    await writeFile(file, `${editedLines.join('\n')}\n`);

    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      cwd: dir,
      gitDiffFallback: true,
    });

    // Finding on line 2 (the unrelated uncommitted change)
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'rev-1',
        type: 'assistant_message',
        text: [
          '```switch-review-findings',
          JSON.stringify([
            {
              file_path: 'service.py',
              line_start: 2,
              line_end: 2,
              severity: 'high',
              category: 'correctness',
              invariant: 'Unrelated line 2 invariant.',
              suggested_fix: 'Restore line 2.',
            },
            {
              file_path: 'service.py',
              line_start: 20,
              line_end: 20,
              severity: 'medium',
              category: 'correctness',
              invariant: 'Line 20 invariant.',
              suggested_fix: 'Set val_20 = 200.',
            },
          ]),
          '```',
        ].join('\n'),
      }),
      'ep-1'
    );

    // Edit at line 20 should NOT pull in line 2 from git diff
    recorder.ingest(
      itemEvent('item.completed', 't2', {
        id: 'edit-unique',
        type: 'file_change',
        payload: { file_path: file, old_string: 'val_20 = 20', new_string: 'val_20 = 200' },
      }),
      'ep-1'
    );

    // Ambiguous new_string falls back to git diff and MUST be labelled git_fallback + cumulative
    recorder.ingest(
      itemEvent('item.completed', 't2', {
        id: 'edit-ambig',
        type: 'file_change',
        payload: { file_path: file, old_string: 'dup = 1', new_string: 'dup = 0' },
      }),
      'ep-1'
    );

    // structuredPatch is used directly without falling back to git diff
    recorder.ingest(
      itemEvent(
        'item.completed',
        't2',
        {
          id: 'edit-patch',
          type: 'file_change',
          payload: { file_path: file, old_string: 'dup = 0', new_string: 'dup = 2' },
        },
        {
          source: 'claude',
          payload: {
            tool_use_result: {
              type: 'update',
              structuredPatch: [
                {
                  oldStart: 30,
                  oldLines: 1,
                  newStart: 30,
                  newLines: 1,
                  lines: ['-dup = 0', '+dup = 2'],
                },
              ],
            },
          },
        }
      ),
      'ep-1'
    );
    await recorder.flush();

    const events = await readEvents(logPath);
    const edits = events.filter((e) => e.event_type === 'edit_snapshot');
    const uniqueEdit = edits.find((e) => e.item_id === 'edit-unique');
    const ambigEdit = edits.find((e) => e.item_id === 'edit-ambig');
    const patchEdit = edits.find((e) => e.item_id === 'edit-patch');

    expect(uniqueEdit).toMatchObject({
      diff_source: 'edit_tool',
      diff_cumulative: false,
      is_new_file: false,
    });
    expect(uniqueEdit?.unified_diff).toContain('@@ -20,1 +20,1 @@');
    expect(uniqueEdit?.unified_diff).not.toContain('val_2 = 999');

    expect(ambigEdit).toMatchObject({
      diff_source: 'git_fallback',
      diff_cumulative: true,
      is_new_file: false,
    });

    expect(patchEdit).toMatchObject({
      diff_source: 'edit_tool',
      diff_cumulative: false,
      is_new_file: false,
    });
    expect(patchEdit?.unified_diff).toContain('@@ -30,1 +30,1 @@');

    const findings = events.filter((e) => e.event_type === 'review_finding');
    const resolved = events.filter((e) => e.event_type === 'finding_resolved');
    expect(findings).toHaveLength(2);
    expect(findings[0]?.git_head_sha).toBeTruthy();
    expect(findings[0]?.git_head_sha).toBe(findings[1]?.git_head_sha);
    expect(resolved.map((r) => r.finding_id)).toEqual([findings[1]?.finding_id]);
  });

  it('records failed file_change as tool_event without edit_snapshot, resolution, or follow-up window', async () => {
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
        id: 'rf-1',
        type: 'assistant_message',
        text: [
          '```switch-review-findings',
          JSON.stringify([
            {
              file_path: 'a.ts',
              line_start: 1,
              line_end: 5,
              severity: 'high',
              category: 'correctness',
              invariant: 'Must guard null.',
              suggested_fix: 'Add check.',
            },
          ]),
          '```',
        ].join('\n'),
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't2', {
        id: 'bad-edit',
        type: 'file_change',
        status: 'failed',
        tool: 'Edit',
        payload: { file_path: 'a.ts', old_string: 'missing', new_string: 'fixed' },
        text: 'old_string not found in file',
      }),
      'ep-1'
    );
    recorder.recordHumanIntervention({
      turnId: 't3',
      kind: 'follow_up_after_edit',
      userText: 'should not log',
      origin: humanOrigin,
      ts: '2026-12-28T17:01:00Z',
    });
    await recorder.flush();

    const events = await readEvents(logPath);
    expect(events.filter((e) => e.event_type === 'edit_snapshot')).toHaveLength(0);
    expect(events.filter((e) => e.event_type === 'finding_resolved')).toHaveLength(0);
    expect(events.filter((e) => e.event_type === 'human_intervention')).toHaveLength(0);
    const tools = events.filter((e) => e.event_type === 'tool_event');
    expect(tools).toHaveLength(1);
    expect(tools[0]).toMatchObject({
      item_id: 'bad-edit',
      item_type: 'file_change',
      tool_name: 'Edit',
      status: 'failed',
      target_path: 'a.ts',
      is_error: true,
      error_snippet: 'old_string not found in file',
    });
  });

  it('distinguishes Write creations from overwrites and falls back to git show HEAD when started unseen', async () => {
    const dir = await makeTempDir();
    initGitRepo(dir);
    const existing = join(dir, 'existing.txt');
    const tracked = join(dir, 'tracked.txt');
    const created = join(dir, 'new.txt');
    const initialLines = Array.from({ length: 12 }, (_, i) => `row_${i + 1}`);
    await writeFile(existing, `${initialLines.join('\n')}\n`);
    await writeFile(tracked, 'alpha\nbeta\ngamma\n');
    execFileSync('git', ['add', 'existing.txt', 'tracked.txt'], { cwd: dir });
    execFileSync('git', ['commit', '-m', 'init'], { cwd: dir });

    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      cwd: dir,
      gitDiffFallback: true,
    });

    // Creation with item.started before write
    recorder.ingest(
      itemEvent('item.started', 't1', {
        id: 'w-new',
        type: 'file_change',
        payload: { file_path: created, content: 'hello\nworld\n' },
      }),
      'ep-1'
    );
    await new Promise((r) => setTimeout(r, 25));
    await writeFile(created, 'hello\nworld\n');
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'w-new',
        type: 'file_change',
        payload: { file_path: created, content: 'hello\nworld\n' },
      }),
      'ep-1'
    );

    // Overwrite with item.started before write
    const overwritten = [...initialLines];
    overwritten[5] = 'row_6_updated';
    const overwrittenText = `${overwritten.join('\n')}\n`;
    recorder.ingest(
      itemEvent('item.started', 't1', {
        id: 'w-overwrite',
        type: 'file_change',
        payload: { file_path: existing, content: overwrittenText },
      }),
      'ep-1'
    );
    await new Promise((r) => setTimeout(r, 25));
    await writeFile(existing, overwrittenText);
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'w-overwrite',
        type: 'file_change',
        payload: { file_path: existing, content: overwrittenText },
      }),
      'ep-1'
    );

    // Overwrite without item.started falls back to git show HEAD
    await writeFile(tracked, 'alpha\nBETA\ngamma\n');
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'w-git-head',
        type: 'file_change',
        payload: { file_path: tracked, content: 'alpha\nBETA\ngamma\n' },
      }),
      'ep-1'
    );
    await recorder.flush();

    const edits = (await readEvents(logPath)).filter((e) => e.event_type === 'edit_snapshot');
    const newEdit = edits.find((e) => e.item_id === 'w-new');
    const overwriteEdit = edits.find((e) => e.item_id === 'w-overwrite');
    const headEdit = edits.find((e) => e.item_id === 'w-git-head');

    expect(newEdit).toMatchObject({
      diff_source: 'write_tool',
      diff_cumulative: false,
      is_new_file: true,
    });
    expect(newEdit?.unified_diff).toContain('--- /dev/null');
    expect(newEdit?.unified_diff).toContain('@@ -0,0 +1,2 @@');

    expect(overwriteEdit).toMatchObject({
      diff_source: 'write_tool',
      diff_cumulative: false,
      is_new_file: false,
    });
    expect(overwriteEdit?.unified_diff).toContain('-row_6');
    expect(overwriteEdit?.unified_diff).toContain('+row_6_updated');
    expect(overwriteEdit?.unified_diff).not.toContain('+row_1');

    expect(headEdit).toMatchObject({
      diff_source: 'git_fallback',
      diff_cumulative: true,
      is_new_file: false,
    });
    expect(headEdit?.unified_diff).toContain('-beta');
    expect(headEdit?.unified_diff).toContain('+BETA');
  });

  it('extracts exit codes from tool_use_result and failed anchored trailers without scraping passing output', async () => {
    const dir = await makeTempDir();
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-1',
      provider: 'claude',
      gitDiffFallback: false,
    });

    recorder.ingest(
      itemEvent(
        'item.completed',
        't1',
        {
          id: 'cmd-tur',
          type: 'command_execution',
          status: 'failed',
          payload: { command: 'pytest' },
          text: '1 failed',
        },
        { source: 'claude', payload: { tool_use_result: { exitCode: 3 } } }
      ),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'cmd-trailer-start',
        type: 'command_execution',
        status: 'failed',
        payload: { command: 'ruff check' },
        text: 'Exit code 1\nE501 line too long',
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'cmd-trailer-end',
        type: 'command_execution',
        status: 'failed',
        payload: { command: 'mypy' },
        text: 'Found 2 errors\nExit code: 2',
      }),
      'ep-1'
    );
    await recorder.flush();

    const verifies = (await readEvents(logPath)).filter((e) => e.event_type === 'verify_event');
    expect(verifies.map((v) => ({ id: v.item_id, code: v.exit_code, err: v.is_error }))).toEqual([
      { id: 'cmd-tur', code: 3, err: true },
      { id: 'cmd-trailer-start', code: 1, err: true },
      { id: 'cmd-trailer-end', code: 2, err: true },
    ]);
  });

  it('captures built-in tool_call items as tool_event', async () => {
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
        id: 'read-ok',
        type: 'tool_call',
        status: 'completed',
        tool: 'Read',
        payload: { file_path: join(dir, 'README.md') },
        text: '# Hello',
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'grep-fail',
        type: 'tool_call',
        status: 'failed',
        tool: 'Grep',
        payload: { path: join(dir, 'src'), pattern: '[unclosed' },
        text: 'regex parse error: unclosed bracket',
      }),
      'ep-1'
    );
    await recorder.flush();

    const tools = (await readEvents(logPath)).filter((e) => e.event_type === 'tool_event');
    expect(tools).toHaveLength(2);
    expect(tools[0]).toMatchObject({
      item_id: 'read-ok',
      item_type: 'tool_call',
      tool_name: 'Read',
      target_path: 'README.md',
      is_error: false,
      error_snippet: null,
    });
    expect(tools[1]).toMatchObject({
      item_id: 'grep-fail',
      item_type: 'tool_call',
      tool_name: 'Grep',
      target_path: 'src',
      is_error: true,
      error_snippet: 'regex parse error: unclosed bracket',
    });
  });

  it('scrubs common cloud, API, Slack, Google, Bearer, PEM, and .env secrets before writing', async () => {
    const pemHeader = ['-----BEGIN', 'RSA PRIVATE KEY-----'].join(' ');
    const pemFooter = ['-----END', 'RSA PRIVATE KEY-----'].join(' ');
    const fakePem = `${pemHeader}\n${'MIIE'.repeat(12)}\n${pemFooter}`;
    const fakeAws = ['AKIA', '1234567890ABCDEF'].join('');
    const fakeAnthropic = ['sk', 'ant', 'api03', 'AbCdEf1234567890GhIjKl'].join('-');
    const fakeOpenAi = ['sk', 'proj', 'AbCdEf1234567890GhIjKlMnOp'].join('-');
    const fakeSlack = ['xoxb', '1234567890', 'abcdefghij'].join('-');
    const fakeWebhook = [
      'https://hooks.slack.com/services',
      'T00000000',
      'B00000000',
      'XXXXXXXXXXXXXXXX',
    ].join('/');
    const fakeGoogle = ['AIza', 'A'.repeat(35)].join('');
    const fakeGh = ['ghp', 'AbCdEf1234567890GhIjKl'].join('_');
    const fakeGhPat = ['github', 'pat', '11AAAA0000bbbb1111CCCC'].join('_');
    const fakeGhBasic = ['eC1hY2Nlc3MtdG9rZW46', 'AbCdEf1234567890'].join('');
    const fakeStripe = ['sk', 'live', '1234567890ABCDEFGH'].join('_');
    const fakeNpm = ['npm', '1234567890ABCDEFGHIJKLMN'].join('_');
    const fakePypi = ['pypi', 'AbCdEf1234567890GhIjKlMn'].join('-');
    const fakeJwt = ['eyJ' + 'A'.repeat(12), 'eyJ' + 'B'.repeat(12), 'C'.repeat(12)].join('.');
    const fakeBearer = ['eyJ', 'header.payload.signature'].join('');
    const fakeEnvVal = ['super', 'secret', 'value'].join('_');

    const scrubbed = scrubFlightRecorderSecrets({
      pem: fakePem,
      aws: `key=${fakeAws}`,
      anthropic: fakeAnthropic,
      openai: fakeOpenAi,
      slack: fakeSlack,
      webhook: fakeWebhook,
      google: fakeGoogle,
      gh: fakeGh,
      ghPat: fakeGhPat,
      ghBasic: fakeGhBasic,
      stripe: fakeStripe,
      npm: fakeNpm,
      pypi: fakePypi,
      jwt: fakeJwt,
      bearer: `Authorization: Bearer ${fakeBearer}`,
      dotenv: `export DATABASE_PASSWORD=${fakeEnvVal}`,
    });

    for (const secret of [
      fakePem,
      fakeAws,
      fakeAnthropic,
      fakeOpenAi,
      fakeSlack,
      fakeWebhook,
      fakeGoogle,
      fakeGh,
      fakeGhPat,
      fakeGhBasic,
      fakeStripe,
      fakeNpm,
      fakePypi,
      fakeJwt,
      fakeBearer,
      fakeEnvVal,
    ]) {
      expect(JSON.stringify(scrubbed)).not.toContain(secret);
    }
    expect(scrubbed.bearer).toBe('Authorization: Bearer [REDACTED]');
    expect(scrubbed.dotenv).toBe('export DATABASE_PASSWORD=[REDACTED]');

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
        id: 'cmd-secret',
        type: 'command_execution',
        payload: { command: 'cat .env', exitCode: 0 },
        text: `API_TOKEN=${fakeEnvVal}\n${fakeAws}\n${fakeAnthropic}\n`,
      }),
      'ep-1'
    );
    await recorder.flush();
    const raw = await readFile(logPath, 'utf8');
    expect(raw).not.toContain(fakeEnvVal);
    expect(raw).not.toContain(fakeAws);
    expect(raw).not.toContain(fakeAnthropic);
    expect(raw).toContain('API_TOKEN=[REDACTED]');
  });

  it('normalizes git remote URLs across HTTPS and SSH and rejects local paths', () => {
    const https = normalizeGitRemoteUrl('https://user:token@github.com/Acme/Switch.git/');
    const httpDefault = normalizeGitRemoteUrl('http://github.com:80/acme/switch');
    const sshScp = normalizeGitRemoteUrl('git@github.com:Acme/Switch.git');
    const sshUrl = normalizeGitRemoteUrl('ssh://git@github.com:22/acme/switch.git');
    expect(https).toBe('github.com/acme/switch');
    expect(httpDefault).toBe('github.com/acme/switch');
    expect(sshScp).toBe('github.com/acme/switch');
    expect(sshUrl).toBe('github.com/acme/switch');
    expect(normalizeGitRemoteUrl('git://github.com:9418/Acme/Switch.git')).toBe(
      'github.com/acme/switch'
    );
    expect(normalizeGitRemoteUrl('ssh://git@git.example.com:2222/Org/Repo.git')).toBe(
      'git.example.com:2222/org/repo'
    );
    expect(normalizeGitRemoteUrl('/tmp/local-repo')).toBeNull();
    expect(normalizeGitRemoteUrl('./local-repo')).toBeNull();
    expect(normalizeGitRemoteUrl('../local-repo')).toBeNull();
    expect(normalizeGitRemoteUrl('file:///tmp/local-repo')).toBeNull();
    expect(normalizeGitRemoteUrl('C:\\work\\repo')).toBeNull();
  });

  it('detects file languages from extensions and special basenames', () => {
    expect(detectFileLanguage('src/app.py')).toBe('python');
    expect(detectFileLanguage('src/index.ts')).toBe('typescript');
    expect(detectFileLanguage('src/View.tsx')).toBe('tsx');
    expect(detectFileLanguage('src/lib.rs')).toBe('rust');
    expect(detectFileLanguage('specs/model.qnt')).toBe('quint');
    expect(detectFileLanguage('deploy/Dockerfile')).toBe('dockerfile');
    expect(detectFileLanguage('deploy/Dockerfile.dev')).toBe('dockerfile');
    expect(detectFileLanguage('Makefile')).toBe('makefile');
    expect(detectFileLanguage('notes.unknownext')).toBeNull();
    expect(detectFileLanguage(null)).toBeNull();
  });

  it('emits cross-machine repo_id, runtime metadata, context_fingerprint, and file languages in v1', async () => {
    const repo = await makeTempDir();
    const nestedCwd = join(repo, 'packages', 'sub');
    const skillsDir = await makeTempDir();
    const pluginDir = await makeTempDir();
    const logDir = await makeTempDir();
    const logPath = join(logDir, FLIGHT_RECORDER_FILE);

    await mkdir(nestedCwd, { recursive: true });
    await mkdir(join(repo, '.claude', 'skills', 'code-review'), { recursive: true });
    await mkdir(join(skillsDir, 'custom-skill'), { recursive: true });
    await mkdir(join(pluginDir, 'skills', 'plugin-skill'), { recursive: true });

    const rootClaudeContent = 'SECRET_INSTRUCTION_PROSE_NEVER_WRITTEN_TO_LOG\n';
    const nestedAgentsContent = '# Subpackage rules\n';
    const repoSkillContent = '# Repo skill\n';
    const externalSkillContent = '# External skill\n';
    const pluginSkillContent = '# Plugin skill\n';
    const pyprojectContent = '[tool.ruff]\nselect = ["E", "F"]\n';
    const oxlintContent = '{ "rules": {} }\n';
    const tsconfigContent = '{ "compilerOptions": { "strict": true } }\n';

    await writeFile(join(repo, 'CLAUDE.md'), rootClaudeContent);
    await writeFile(join(nestedCwd, 'AGENTS.md'), nestedAgentsContent);
    await writeFile(join(repo, '.claude', 'skills', 'code-review', 'SKILL.md'), repoSkillContent);
    await writeFile(join(skillsDir, 'custom-skill', 'SKILL.md'), externalSkillContent);
    await writeFile(join(pluginDir, 'skills', 'plugin-skill', 'SKILL.md'), pluginSkillContent);
    await writeFile(join(repo, 'pyproject.toml'), pyprojectContent);
    await writeFile(join(repo, '.oxlintrc.json'), oxlintContent);
    await writeFile(join(nestedCwd, 'tsconfig.json'), tsconfigContent);

    initGitRepo(repo);
    execFileSync(
      'git',
      ['remote', 'add', 'origin', 'https://user:pass@github.com/Acme/Switch.git'],
      { cwd: repo }
    );
    execFileSync('git', ['add', '.'], { cwd: repo });
    execFileSync('git', ['commit', '-m', 'init'], { cwd: repo });

    const expectedRepoId = `sha256:${createHash('sha256').update('github.com/acme/switch').digest('hex').slice(0, 16)}`;
    const hashOf = (text: string) => `sha256:${createHash('sha256').update(text).digest('hex')}`;

    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-v1',
      provider: 'claude',
      runtimeMode: 'approval-required',
      cwd: nestedCwd,
      skillsDir,
      pluginDirs: [pluginDir],
      gitDiffFallback: false,
    });

    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'edit-ts',
        type: 'file_change',
        payload: { file_path: join(nestedCwd, 'handler.ts'), old_string: 'a', new_string: 'b' },
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'read-py',
        type: 'tool_call',
        tool: 'Read',
        payload: { file_path: join(repo, 'main.py') },
        text: 'print(1)',
      }),
      'ep-1'
    );
    await recorder.flush();

    const raw = await readFile(logPath, 'utf8');
    expect(raw).not.toContain('SECRET_INSTRUCTION_PROSE_NEVER_WRITTEN_TO_LOG');
    expect(raw).not.toContain(skillsDir);
    expect(raw).not.toContain(pluginDir);

    const events = await readEvents(logPath);
    const meta = events.find((e) => e.event_type === 'session_meta');
    expect(meta).toMatchObject({
      schema_version: FLIGHT_RECORDER_SCHEMA_VERSION,
      provider: 'claude',
      runtime_mode: 'approval-required',
      repo_id: expectedRepoId,
      branch: null,
      base_sha: null,
    });
    expect(meta).not.toHaveProperty('provider_version');
    expect(meta).not.toHaveProperty('sandbox_mode');
    expect(FLIGHT_RECORDER_SCHEMA_VERSION).toBe('flight-recorder-v1');

    const fp = events.find((e) => e.event_type === 'context_fingerprint');
    expect(fp).toBeDefined();
    expect(fp?.truncated).toBe(false);
    expect(fp?.instructions).toEqual([
      { path: 'CLAUDE.md', sha256: hashOf(rootClaudeContent) },
      { path: 'packages/sub/AGENTS.md', sha256: hashOf(nestedAgentsContent) },
    ]);
    expect(fp?.lint_configs).toEqual([
      { path: '.oxlintrc.json', sha256: hashOf(oxlintContent) },
      { path: 'packages/sub/tsconfig.json', sha256: hashOf(tsconfigContent) },
      { path: 'pyproject.toml', sha256: hashOf(pyprojectContent) },
    ]);
    expect(fp?.skills.map((s) => s.path)).toEqual([
      '.claude/skills/code-review/SKILL.md',
      expect.stringMatching(/^plugin:[^/]+\/skills\/plugin-skill\/SKILL\.md$/),
      'skills:custom-skill/SKILL.md',
    ]);
    expect(fp?.skills.find((s) => s.path === 'skills:custom-skill/SKILL.md')?.sha256).toBe(
      hashOf(externalSkillContent)
    );

    const editEvent = events.find((e) => e.event_type === 'edit_snapshot');
    const toolEvent = events.find((e) => e.event_type === 'tool_event');
    expect(editEvent?.language).toBe('typescript');
    expect(toolEvent?.language).toBe('python');
  });

  it('leaves repo_id null when remote origin is absent or a local path', async () => {
    const repo = await makeTempDir();
    const localRemote = await makeTempDir();
    const logDir = await makeTempDir();
    const logPath = join(logDir, FLIGHT_RECORDER_FILE);
    initGitRepo(repo);
    await writeFile(join(repo, 'a.txt'), 'hi\n');
    execFileSync('git', ['add', '.'], { cwd: repo });
    execFileSync('git', ['commit', '-m', 'init'], { cwd: repo });

    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-no-remote',
      provider: 'claude',
      cwd: repo,
      gitDiffFallback: true,
    });
    recorder.ingest(itemEvent('item.started', 't1', { id: 'x1' }), 'ep-1');
    await recorder.flush();

    execFileSync('git', ['remote', 'add', 'origin', localRemote], { cwd: repo });
    recorder.ingest(itemEvent('item.started', 't2', { id: 'x2' }), 'ep-2');
    await recorder.flush();

    const metas = (await readEvents(logPath)).filter((e) => e.event_type === 'session_meta');
    expect(metas.map((m) => m.repo_id)).toEqual([null, null]);
  });

  it('labels plugins from manifest or parent@version, deduplicates symlinked skills, and flags oversized context files', async () => {
    const repo = await makeTempDir();
    const pluginManifest = await makeTempDir();
    const pluginCacheA = join(await makeTempDir(), 'alpha-plugin', '1.2.0');
    const pluginCacheB = join(await makeTempDir(), 'beta-plugin', '1.2.0');
    const logDir = await makeTempDir();
    const logPath = join(logDir, FLIGHT_RECORDER_FILE);
    const warnings: string[] = [];

    await mkdir(join(pluginManifest, '.claude-plugin'), { recursive: true });
    await writeFile(
      join(pluginManifest, '.claude-plugin', 'plugin.json'),
      JSON.stringify({ name: 'manifest-name' })
    );
    await mkdir(join(pluginManifest, 'skills', 's1'), { recursive: true });
    await writeFile(join(pluginManifest, 'skills', 's1', 'SKILL.md'), '# s1\n');

    await mkdir(join(pluginCacheA, 'skills', 'a'), { recursive: true });
    await writeFile(join(pluginCacheA, 'skills', 'a', 'SKILL.md'), '# a\n');
    await mkdir(join(pluginCacheB, 'skills', 'b'), { recursive: true });
    await writeFile(join(pluginCacheB, 'skills', 'b', 'SKILL.md'), '# b\n');

    // Symlinked duplicate skill inside repo
    await mkdir(join(repo, '.claude', 'skills', 'real'), { recursive: true });
    await writeFile(join(repo, '.claude', 'skills', 'real', 'SKILL.md'), '# real\n');
    await symlink(
      join(repo, '.claude', 'skills', 'real'),
      join(repo, '.claude', 'skills', 'alias')
    );

    // Oversized CLAUDE.md (> 5 MiB) triggers truncated + warning
    await writeFile(join(repo, 'CLAUDE.md'), Buffer.alloc(5 * 1024 * 1024 + 16, 'x'));

    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-fp-edge',
      provider: 'claude',
      cwd: repo,
      pluginDirs: [pluginManifest, pluginCacheA, pluginCacheB],
      gitDiffFallback: false,
      onWarning: (msg) => warnings.push(msg),
    });
    recorder.ingest(itemEvent('item.started', 't1', { id: 'x1' }), 'ep-1');
    await recorder.flush();

    const fp = (await readEvents(logPath)).find((e) => e.event_type === 'context_fingerprint');
    expect(fp?.truncated).toBe(true);
    expect(warnings.some((w) => w.includes('failed to hash context file CLAUDE.md'))).toBe(true);
    expect(fp?.skills.map((s) => s.path)).toEqual([
      expect.stringMatching(/^\.claude\/skills\/(?:real|alias)\/SKILL\.md$/),
      'plugin:alpha-plugin@1.2.0/skills/a/SKILL.md',
      'plugin:beta-plugin@1.2.0/skills/b/SKILL.md',
      'plugin:manifest-name/skills/s1/SKILL.md',
    ]);
  });

  it('links check failures to introducing and fixing edits via failure_fix_pair', async () => {
    const dir = await makeTempDir();
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-p2-links',
      provider: 'claude',
      cwd: dir,
      gitDiffFallback: false,
    });

    // Edit 1 introduces a type issue at line 10
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'edit-intro',
        type: 'file_change',
        payload: { file_path: join(dir, 'mod.py') },
        text: '--- a/mod.py\n+++ b/mod.py\n@@ -10,1 +10,1 @@\n-x: int = 1\n+x: int = "bad"',
      }),
      'ep-1'
    );
    // mypy reports the error on line 10
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'verify-fail',
        type: 'command_execution',
        status: 'failed',
        payload: { command: 'mypy mod.py', exitCode: 1 },
        text: `${join(dir, 'mod.py')}:10:10: error: Incompatible types in assignment  [assignment]\n`,
      }),
      'ep-1'
    );
    // Edit 2 fixes line 10
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'edit-fix',
        type: 'file_change',
        payload: { file_path: join(dir, 'mod.py') },
        text: '--- a/mod.py\n+++ b/mod.py\n@@ -10,1 +10,1 @@\n-x: int = "bad"\n+x: int = 2',
      }),
      'ep-1'
    );
    // Unrelated passing command must NOT close the mypy failure
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'verify-unrelated',
        type: 'command_execution',
        status: 'completed',
        payload: { command: 'cat ruff.toml', exitCode: 0 },
        text: '[lint]',
      }),
      'ep-1'
    );
    // Out-of-scope mypy rerun must NOT close mod.py's failure
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'verify-other-file',
        type: 'command_execution',
        status: 'completed',
        payload: { command: 'mypy other.py', exitCode: 0 },
        text: 'Success: no issues found in 1 source file',
      }),
      'ep-1'
    );
    // Unparseable crash rerun must NOT close mod.py's failure
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'verify-crash',
        type: 'command_execution',
        status: 'failed',
        payload: { command: 'mypy mod.py', exitCode: 2 },
        text: 'mypy: internal error',
      }),
      'ep-1'
    );
    // Same mypy error moved from line 10 to line 11 must update line, NOT close as fixed
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'verify-still-fail',
        type: 'command_execution',
        status: 'failed',
        payload: { command: 'mypy mod.py', exitCode: 1 },
        text: 'mod.py:11:10: error: Incompatible types in assignment  [assignment]\n',
      }),
      'ep-1'
    );
    // Passing mypy run closes the failure and links intro -> fix
    recorder.ingest(
      itemEvent('item.completed', 't2', {
        id: 'verify-pass',
        type: 'command_execution',
        status: 'completed',
        payload: { command: 'mypy mod.py', exitCode: 0 },
        text: 'Success: no issues found in 1 source file',
      }),
      'ep-1'
    );
    await recorder.flush();

    const events = await readEvents(logPath);
    const verifyFail = events
      .filter((e) => e.event_type === 'verify_event')
      .find((e) => e.item_id === 'verify-fail');
    expect(verifyFail?.parsed_failures).toEqual([
      {
        tool: 'mypy',
        rule_id: 'assignment',
        file_path: 'mod.py',
        line: 10,
        col: 10,
        message: 'Incompatible types in assignment',
      },
    ]);
    expect(verifyFail?.parsed_failures_truncated).toBe(false);

    const pairs = events.filter((e) => e.event_type === 'failure_fix_pair');
    expect(pairs).toEqual([
      expect.objectContaining({
        tool: 'mypy',
        rule_id: 'assignment',
        file_path: 'mod.py',
        line: 11,
        introduced_by_edit_id: 'edit-intro',
        failed_verify_id: 'verify-still-fail',
        fixed_by_edit_ids: ['edit-fix'],
        passed_verify_id: 'verify-pass',
        passed_turn_id: 't2',
      }),
    ]);
  });

  it('detects edit_churn for overlapping self-re-edits and reverts, and suppresses after human input', async () => {
    const dir = await makeTempDir();
    const target = join(dir, 'calc.ts');
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-p2-churn',
      provider: 'claude',
      cwd: dir,
      gitDiffFallback: false,
    });

    await writeFile(target, 'export const v = 1;\n');
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'e1',
        type: 'file_change',
        payload: { file_path: target },
        text: '--- a/calc.ts\n+++ b/calc.ts\n@@ -1,2 +1,2 @@\n-v = 0\n+v = 1',
      }),
      'ep-1'
    );
    await recorder.flush();

    await writeFile(target, 'export const v = 2;\n');
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'e2',
        type: 'file_change',
        payload: { file_path: target },
        text: '--- a/calc.ts\n+++ b/calc.ts\n@@ -1,2 +1,2 @@\n-v = 1\n+v = 2',
      }),
      'ep-1'
    );
    await recorder.flush();

    // Revert back to exact hash of e1
    await writeFile(target, 'export const v = 1;\n');
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'e3',
        type: 'file_change',
        payload: { file_path: target },
        text: '--- a/calc.ts\n+++ b/calc.ts\n@@ -1,2 +1,2 @@\n-v = 2\n+v = 1',
      }),
      'ep-1'
    );
    await recorder.flush();

    // Human message resets churn chain
    recorder.recordHumanIntervention({
      turnId: 't2',
      kind: 'follow_up_after_edit',
      userText: 'actually make it 3',
      origin: humanOrigin,
    });
    await writeFile(target, 'export const v = 3;\n');
    recorder.ingest(
      itemEvent('item.completed', 't2', {
        id: 'e4',
        type: 'file_change',
        payload: { file_path: target },
        text: '--- a/calc.ts\n+++ b/calc.ts\n@@ -1,2 +1,2 @@\n-v = 1\n+v = 3',
      }),
      'ep-1'
    );
    await recorder.flush();

    // Restoring e1's exact content AFTER a human message must NOT be flagged as a revert
    await writeFile(target, 'export const v = 1;\n');
    recorder.ingest(
      itemEvent('item.completed', 't2', {
        id: 'e5',
        type: 'file_change',
        payload: { file_path: target },
        text: '--- a/calc.ts\n+++ b/calc.ts\n@@ -1,2 +1,2 @@\n-v = 3\n+v = 1',
      }),
      'ep-1'
    );
    await recorder.flush();

    const churns = (await readEvents(logPath)).filter((e) => e.event_type === 'edit_churn');
    expect(churns).toHaveLength(3);
    expect(churns[0]).toMatchObject({
      item_id: 'e2',
      prior_edit_id: 'e1',
      reverted_to_edit_id: null,
      same_turn: true,
      overlap_lines: 2,
      is_revert: false,
    });
    expect(churns[1]).toMatchObject({
      item_id: 'e3',
      prior_edit_id: 'e2',
      reverted_to_edit_id: 'e1',
      same_turn: true,
      is_revert: true,
    });
    // e5 overlaps e4 (same turn, after human), NOT flagged as revert to pre-human e1
    expect(churns[2]).toMatchObject({
      item_id: 'e5',
      prior_edit_id: 'e4',
      reverted_to_edit_id: null,
      same_turn: true,
      is_revert: false,
    });
  });

  it('emits repeated_tool_error on consecutive identical failures and resets on success', async () => {
    const dir = await makeTempDir();
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-p2-repeat',
      provider: 'claude',
      cwd: dir,
      gitDiffFallback: false,
    });

    for (const id of ['f1', 'f2', 'f3']) {
      recorder.ingest(
        itemEvent('item.completed', 't1', {
          id,
          type: 'file_change',
          status: 'failed',
          tool: 'Edit',
          payload: { file_path: 'a.ts', old_string: 'nope', new_string: 'ok' },
          text: 'old_string not found',
        }),
        'ep-1'
      );
    }
    // Different error on same command resets streak; same error with different timing repeats
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'v1',
        type: 'command_execution',
        status: 'failed',
        payload: { command: 'pytest test_x.py', exitCode: 1 },
        text: 'AssertionError: a\n1 failed in 0.53s',
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'v2',
        type: 'command_execution',
        status: 'failed',
        payload: { command: 'pytest test_x.py', exitCode: 1 },
        text: 'AssertionError: b\n1 failed in 0.61s',
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'v3',
        type: 'command_execution',
        status: 'failed',
        payload: { command: 'pytest test_x.py', exitCode: 1 },
        text: 'AssertionError: b\n1 failed in 0.91s',
      }),
      'ep-1'
    );
    await recorder.flush();

    const repeats = (await readEvents(logPath)).filter(
      (e) => e.event_type === 'repeated_tool_error'
    );
    expect(repeats).toHaveLength(3);
    expect(repeats[0]).toMatchObject({
      source_event_type: 'tool_event',
      tool_name: 'Edit',
      target_path: 'a.ts',
      repeat_count: 2,
      item_ids: ['f1', 'f2'],
    });
    expect(repeats[1]).toMatchObject({
      source_event_type: 'tool_event',
      tool_name: 'Edit',
      target_path: 'a.ts',
      repeat_count: 3,
      item_ids: ['f1', 'f2', 'f3'],
    });
    expect(repeats[2]).toMatchObject({
      source_event_type: 'verify_event',
      tool_name: 'pytest',
      repeat_count: 2,
      item_ids: ['v2', 'v3'],
    });
  });

  it('does not leak old-epoch edits or failures into a new epoch after resetEpoch', async () => {
    const dir = await makeTempDir();
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-epoch-isolation',
      provider: 'claude',
      cwd: dir,
      gitDiffFallback: false,
    });

    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'old-fail',
        type: 'command_execution',
        status: 'failed',
        payload: { command: 'mypy mod.py', exitCode: 1 },
        text: 'mod.py:5:1: error: Boom  [misc]\n',
      }),
      'ep-1'
    );
    // Trigger epoch reset immediately while old-fail is queued
    recorder.ingest(
      itemEvent('item.completed', 't2', {
        id: 'new-edit',
        type: 'file_change',
        payload: { file_path: join(dir, 'mod.py') },
        text: '--- a/mod.py\n+++ b/mod.py\n@@ -5,1 +5,1 @@\n-a\n+b',
      }),
      'ep-2'
    );
    recorder.ingest(
      itemEvent('item.completed', 't2', {
        id: 'new-pass',
        type: 'command_execution',
        status: 'completed',
        payload: { command: 'mypy mod.py', exitCode: 0 },
        text: 'Success: no issues found',
      }),
      'ep-2'
    );
    await recorder.flush();

    const pairs = (await readEvents(logPath)).filter((e) => e.event_type === 'failure_fix_pair');
    expect(pairs).toHaveLength(0);
  });

  it.each([
    ['Please revert that last change', 'revert_request'],
    ['Undo the edit to router.py', 'revert_request'],
    ["Don't undo that", 'uncertain'],
    ["Don't revert the migration", 'uncertain'],
    ['No need to roll back', 'uncertain'],
    ["That's wrong, don't remove the timeout", 'correction'],
    ['That’s wrong, don’t remove the timeout', 'correction'],
    ['Still failing after your fix', 'correction'],
    ['The output should be JSON', 'uncertain'],
    ['Use tabs instead of spaces', 'uncertain'],
    ['Now fix the bug in parser.ts', 'uncertain'],
    ['Why did that test fail?', 'question'],
    ['Why is this broken?', 'question'],
    ['Should we revert that?', 'question'],
    ['Can you also add a regression test?', 'new_requirement'],
    ['Now implement the export helper', 'new_requirement'],
    ['Let’s add a test', 'new_requirement'],
    ['Next, add a CLI flag', 'new_requirement'],
    ['Next: write tests', 'new_requirement'],
    ['Also, add a test', 'new_requirement'],
    ['ok', 'uncertain'],
    ['continue', 'uncertain'],
    ['   ', 'uncertain'],
  ] as const)('classifyHumanIntervention(%j) -> %s', (text, expected) => {
    expect(classifyHumanIntervention(text)).toBe(expected);
  });

  it('classifies human interventions conservatively and records category_heuristic', async () => {
    const dir = await makeTempDir();
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-p3-cat',
      provider: 'claude',
      gitDiffFallback: false,
    });
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'e1',
        type: 'file_change',
        payload: { file_path: 'a.ts', old_string: '1', new_string: '2' },
      }),
      'ep-1'
    );
    recorder.recordHumanIntervention({
      turnId: 't2',
      kind: 'follow_up_after_edit',
      userText: 'Please revert that change',
      origin: humanOrigin,
      ts: '2026-12-28T17:01:00Z',
    });
    recorder.recordHumanIntervention({
      turnId: 't2',
      kind: 'steer',
      userText: 'Why did that break?',
      origin: humanOrigin,
    });
    recorder.ingest(
      {
        ...base,
        type: 'request.opened',
        turnId: 't2',
        requestId: 'req-1',
        requestType: 'command_execution_approval',
        title: 'rm -rf dist',
        options: [{ decision: 'decline', label: 'Decline' }],
      },
      'ep-1'
    );
    recorder.ingest(
      { ...base, type: 'request.resolved', requestId: 'req-1', decision: 'decline' },
      'ep-1'
    );
    await recorder.flush();

    const humans = (await readEvents(logPath)).filter((e) => e.event_type === 'human_intervention');
    expect(humans.map((h) => ({ kind: h.kind, category: h.category_heuristic }))).toEqual([
      { kind: 'follow_up_after_edit', category: 'revert_request' },
      { kind: 'steer', category: 'question' },
      { kind: 'approval_decline', category: 'uncertain' },
    ]);
  });

  it('records git_commit_event for successful git commit and gh pr create only', async () => {
    expect(detectGitPublishAction('git commit -m "msg"')).toBe('commit');
    expect(detectGitPublishAction('git add . && git -C /repo commit -m "msg"')).toBe('commit');
    expect(detectGitPublishAction('gh pr create --title "x"')).toBe('pr_create');
    expect(detectGitPublishAction('echo "git commit"')).toBeNull();
    expect(detectGitPublishAction('grep "gh pr create" README.md')).toBeNull();
    expect(detectGitPublishActions('echo "a; git commit -m x"')).toEqual([]);
    expect(detectGitPublishActions('git commit --dry-run -m "x"')).toEqual([]);
    expect(detectGitPublishActions('git commit -m "msg" && gh pr create --fill')).toEqual([
      { action: 'commit', gitCwd: null },
      { action: 'pr_create', gitCwd: null },
    ]);
    expect(detectGitPublishActions('git -C /other commit -m "x"')).toEqual([
      { action: 'commit', gitCwd: '/other' },
    ]);
    expect(detectGitPublishActions('cd sub && git commit -m "x"')).toEqual([
      { action: 'commit', gitCwd: 'sub' },
    ]);
    expect(parseGitCommitOutput('[feat/x 1234abc] add feature')).toEqual({
      branch: 'feat/x',
      commitSha: '1234abc',
    });
    expect(parseGitCommitOutput('[main (root-commit) deadbee] initial')).toEqual({
      branch: 'main',
      commitSha: 'deadbee',
    });
    expect(parseGitCommitOutput('[detached HEAD 0123456789] detached')).toEqual({
      branch: 'HEAD',
      commitSha: '0123456789',
    });
    expect(parseGitCommitOutput('[main abc] short')).toBeNull();
    expect(extractPullRequestUrl('Created https://github.com/org/repo/pull/42\n')).toEqual({
      url: 'https://github.com/org/repo/pull/42',
      host: 'github.com',
      repoSlug: 'org/repo',
      number: 42,
    });

    const repo = await makeTempDir();
    const logDir = await makeTempDir();
    const logPath = join(logDir, FLIGHT_RECORDER_FILE);
    initGitRepo(repo);
    await writeFile(join(repo, 'file.py'), 'x = 1\n');
    execFileSync('git', ['add', 'file.py'], { cwd: repo });
    execFileSync('git', ['commit', '-m', 'init'], { cwd: repo });
    const sha = execFileSync('git', ['rev-parse', 'HEAD'], { cwd: repo, encoding: 'utf8' }).trim();
    const branch = execFileSync('git', ['rev-parse', '--abbrev-ref', 'HEAD'], {
      cwd: repo,
      encoding: 'utf8',
    }).trim();

    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-p4-git',
      provider: 'claude',
      cwd: repo,
      gitDiffFallback: false,
    });
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'c-fail',
        type: 'command_execution',
        status: 'failed',
        payload: { command: 'git commit -m "fail"', exitCode: 1 },
        text: 'nothing to commit',
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'c-echo',
        type: 'command_execution',
        status: 'completed',
        payload: { command: 'echo "git commit"', exitCode: 0 },
        text: 'git commit',
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'c-commit',
        type: 'command_execution',
        status: 'completed',
        payload: { command: 'git commit -m "init"', exitCode: 0 },
        text: '[main abc] init',
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'c-pr',
        type: 'command_execution',
        status: 'completed',
        payload: { command: 'gh pr create --fill', exitCode: 0 },
        text: 'https://github.com/acme/switch/pull/123\n',
      }),
      'ep-1'
    );
    await recorder.flush();

    const commits = (await readEvents(logPath)).filter((e) => e.event_type === 'git_commit_event');
    expect(commits).toHaveLength(2);
    expect(commits[0]).toMatchObject({
      item_id: 'c-commit',
      action: 'commit',
      commit_sha: sha,
      branch,
      pr_url: null,
      pr_number: null,
    });
    expect(commits[1]).toMatchObject({
      item_id: 'c-pr',
      action: 'pr_create',
      commit_sha: sha,
      branch,
      pr_url: 'https://github.com/acme/switch/pull/123',
      pr_number: 123,
    });
  });

  it('emits both commit and pr_create events, honours -C/cd, and trusts commit output when HEAD moved', async () => {
    const mainRepo = await makeTempDir();
    const otherRepo = await makeTempDir();
    const logDir = await makeTempDir();
    const logPath = join(logDir, FLIGHT_RECORDER_FILE);

    initGitRepo(mainRepo);
    await writeFile(join(mainRepo, 'a.txt'), 'main\n');
    execFileSync('git', ['add', 'a.txt'], { cwd: mainRepo });
    execFileSync('git', ['commit', '-m', 'main init'], { cwd: mainRepo });

    initGitRepo(otherRepo);
    await writeFile(join(otherRepo, 'b.txt'), 'other\n');
    execFileSync('git', ['add', 'b.txt'], { cwd: otherRepo });
    execFileSync('git', ['commit', '-m', 'other init'], { cwd: otherRepo });
    const otherSha = execFileSync('git', ['rev-parse', 'HEAD'], {
      cwd: otherRepo,
      encoding: 'utf8',
    }).trim();
    const otherBranch = execFileSync('git', ['rev-parse', '--abbrev-ref', 'HEAD'], {
      cwd: otherRepo,
      encoding: 'utf8',
    }).trim();

    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-p4-multi',
      provider: 'claude',
      cwd: mainRepo,
      gitDiffFallback: false,
    });

    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'c-both',
        type: 'command_execution',
        status: 'completed',
        payload: {
          command: `git -C "${otherRepo}" commit -m "other" && gh pr create --fill`,
          exitCode: 0,
        },
        text: `[${otherBranch} ${otherSha.slice(0, 7)}] other\nhttps://github.com/acme/switch/pull/77\n`,
      }),
      'ep-1'
    );
    recorder.ingest(
      itemEvent('item.completed', 't1', {
        id: 'c-moved',
        type: 'command_execution',
        status: 'completed',
        payload: { command: 'git commit -m "earlier"', exitCode: 0 },
        text: '[feat/earlier abcdef1] earlier\n',
      }),
      'ep-1'
    );
    await recorder.flush();

    const commits = (await readEvents(logPath)).filter((e) => e.event_type === 'git_commit_event');
    expect(commits).toHaveLength(3);
    expect(commits[0]).toMatchObject({
      item_id: 'c-both',
      action: 'commit',
      commit_sha: otherSha,
      branch: otherBranch,
      pr_url: null,
      pr_number: null,
    });
    expect(commits[1]).toMatchObject({
      item_id: 'c-both',
      action: 'pr_create',
      pr_url: 'https://github.com/acme/switch/pull/77',
      pr_number: 77,
    });
    expect(commits[2]).toMatchObject({
      item_id: 'c-moved',
      action: 'commit',
      commit_sha: 'abcdef1',
      branch: 'feat/earlier',
    });
  });
});
