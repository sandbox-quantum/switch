import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Command, Session } from '@switch-console/shared/session-v1';
import { afterEach, describe, expect, it } from 'vitest';
import { ClaudeAdapter } from '../claude/claude-adapter';
import { createFakeSdk } from '../claude/fake-sdk';
import type { ProviderRuntimeEvent } from '../events';
import { abandonWaits, announcing, changed, until } from '../testing/until';
import { FLIGHT_RECORDER_FILE, FlightRecorder, type FlightRecorderEvent } from './flight-recorder';
import { Redactions } from './redaction';
import { HostedSession } from './session-host';

const tempDirs: string[] = [];

async function makeTempDir(prefix: string): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), prefix));
  tempDirs.push(dir);
  return dir;
}

afterEach(async () => {
  try {
    await Promise.all(tempDirs.splice(0).map((d) => rm(d, { recursive: true, force: true })));
  } finally {
    abandonWaits();
  }
});

function initGitRepo(dir: string): void {
  execFileSync('git', ['init'], { cwd: dir });
  execFileSync('git', ['config', 'user.email', 'test@example.com'], { cwd: dir });
  execFileSync('git', ['config', 'user.name', 'Test'], { cwd: dir });
}

function sendCommand(commandId: string, text: string): Command {
  return {
    contractVersion: 1,
    commandId,
    sessionId: 'smoke-session',
    epoch: 'smoke-epoch',
    origin: {
      surface: 'console',
      actorId: 'user-1',
      roomId: null,
      threadId: null,
      messageId: null,
    },
    body: {
      type: 'message.send',
      delivery: 'queue',
      text,
      attachments: [],
    },
  };
}

function assistantMsg(id: string, content: Record<string, unknown>[]) {
  return {
    type: 'assistant',
    parent_tool_use_id: null,
    uuid: `assistant-${id}`,
    session_id: 'native-smoke',
    message: { id, role: 'assistant', content },
  };
}

function resultMsg(uuids: string[]) {
  return {
    type: 'result',
    subtype: 'success',
    is_error: false,
    user_message_uuid: uuids.at(-1),
    user_message_uuids: uuids,
    terminal_reason: 'completed',
    uuid: `result-${uuids.join('-')}`,
    session_id: 'native-smoke',
  };
}

async function readEvents(path: string): Promise<FlightRecorderEvent[]> {
  const raw = await readFile(path, 'utf8');
  return raw
    .split('\n')
    .filter(Boolean)
    .map((line) => JSON.parse(line) as FlightRecorderEvent);
}

describe('FlightRecorder smoke & benchmark', () => {
  it('replays real ClaudeAdapter SDK messages through HostedSession preserving Edit hunks and bashEditDiff', async () => {
    const root = await makeTempDir('fr-smoke-root-');
    const repo = await makeTempDir('fr-smoke-repo-');
    initGitRepo(repo);

    const modLines = Array.from({ length: 60 }, (_, idx) => `line_${idx + 1} = ${idx + 1}`);
    modLines[1] = 'timeout_s = 0';
    const modPath = join(repo, 'mod.py');
    const otherPath = join(repo, 'other.py');
    await writeFile(modPath, `${modLines.join('\n')}\n`);
    await writeFile(otherPath, 'a = 1\n');
    execFileSync('git', ['add', 'mod.py', 'other.py'], { cwd: repo });
    execFileSync('git', ['commit', '-m', 'init'], { cwd: repo });

    const sdk = createFakeSdk();
    const adapter = new ClaudeAdapter({ query: sdk.query, claudeExecutablePath: '/bin/claude' });
    const redactions = new Redactions();
    const config = {
      session: {
        sessionId: 'smoke-session',
        agentId: 'agent-smoke',
        hostId: 'host-smoke',
        epoch: 'smoke-epoch',
        provider: 'claude',
        status: 'starting',
        connectivity: 'online',
        pendingRequestIds: [],
        capabilities: {
          input: 'steer' as const,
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
        sessionId: 'smoke-session',
        cwd: repo,
        runtimeMode: 'approval-required' as const,
        env: { PATH: '/usr/bin', HOME: repo },
        mcpServers: {},
        connectorMcpServers: [],
      },
      redactions,
      flightRecorder: { enabled: true, gitDiffFallback: true },
    };

    let expectedModHash = '';
    const host = await HostedSession.start(root, config, announcing(adapter));
    host.onPublished(changed);
    try {
      await until(() => expect(host.snapshot().session.status).toBe('ready'));

      // Turn 1: agent emits code-review findings (lines 2-3 and unrelated lines 50-55)
      await host.command(sendCommand('t1', 'Review mod.py'));
      const sent1 = await sdk.latest().waitForSent(1);
      const u1 = sent1[0]?.uuid ?? 'u1';
      const reviewText = [
        'Found two items:',
        '```switch-review-findings',
        JSON.stringify([
          {
            file_path: 'mod.py',
            line_start: 2,
            line_end: 3,
            severity: 'high',
            category: 'reliability',
            invariant: 'Timeouts must be positive.',
            suggested_fix: 'Set timeout_s = 30.',
          },
          {
            file_path: 'mod.py',
            line_start: 50,
            line_end: 55,
            severity: 'low',
            category: 'style',
            invariant: 'Unrelated finding far away.',
            suggested_fix: 'Leave alone.',
          },
        ]),
        '```',
      ].join('\n');
      sdk.latest().emit(assistantMsg('m1', [{ type: 'text', text: reviewText }]));
      sdk.latest().emit(resultMsg([u1]));
      await until(() => expect(host.snapshot().turns[0]?.status).toBe('completed'));

      // Turn 2: Edit mod.py line 2 on disk + emit Edit, Bash with bashEditDiff, and code_mode_exec
      await host.command(sendCommand('t2', 'Fix the timeout'));
      const sent2 = await sdk.latest().waitForSent(2);
      const u2 = sent2[1]?.uuid ?? 'u2';

      modLines[1] = 'timeout_s = 30';
      const updatedMod = `${modLines.join('\n')}\n`;
      await writeFile(modPath, updatedMod);
      expectedModHash = `sha256:${createHash('sha256').update(updatedMod).digest('hex')}`;

      sdk.latest().emit(
        assistantMsg('m2', [
          {
            type: 'tool_use',
            id: 'tu-edit',
            name: 'Edit',
            input: {
              file_path: modPath,
              old_string: 'timeout_s = 0',
              new_string: 'timeout_s = 30',
            },
          },
          {
            type: 'tool_use',
            id: 'tu-bash',
            name: 'Bash',
            input: { command: 'python3 patch_other.py' },
          },
          {
            type: 'tool_use',
            id: 'tu-cm',
            name: 'mcp__fondue__code_mode_exec',
            input: { code: 'github.list_issues(page=1)', language: 'python' },
          },
        ])
      );
      sdk.latest().emit({
        type: 'user',
        session_id: 'native-smoke',
        uuid: 'ur-1',
        message: {
          role: 'user',
          content: [{ type: 'tool_result', tool_use_id: 'tu-edit', content: 'Updated mod.py' }],
        },
      });
      sdk.latest().emit({
        type: 'user',
        session_id: 'native-smoke',
        uuid: 'ur-2',
        message: {
          role: 'user',
          content: [{ type: 'tool_result', tool_use_id: 'tu-bash', content: '' }],
        },
        tool_use_result: {
          bashEditDiff: {
            files: [
              {
                filePath: otherPath,
                hunks: [
                  {
                    oldStart: 1,
                    oldLines: 1,
                    newStart: 1,
                    newLines: 1,
                    lines: ['-a = 1', '+a = 2'],
                  },
                ],
              },
            ],
          },
        },
      });
      sdk.latest().emit({
        type: 'user',
        session_id: 'native-smoke',
        uuid: 'ur-3',
        message: {
          role: 'user',
          content: [
            {
              type: 'tool_result',
              tool_use_id: 'tu-cm',
              content: JSON.stringify({
                blocked: false,
                decision: 'allow',
                exit_code: 1,
                stderr: 'TypeError: bad kwarg',
              }),
            },
          ],
        },
      });
      sdk.latest().emit(resultMsg([u2]));
      await until(() => expect(host.snapshot().turns[1]?.status).toBe('completed'));
    } finally {
      await host.shutdown();
    }

    const events = await readEvents(join(root, FLIGHT_RECORDER_FILE));
    const meta = events.find((e) => e.event_type === 'session_meta');
    expect(meta?.runtime_mode).toBe('approval-required');
    expect(events.some((e) => e.event_type === 'context_fingerprint')).toBe(true);

    const edits = events.filter((e) => e.event_type === 'edit_snapshot');
    const modEdit = edits.find((e) => e.file_path === 'mod.py');
    const otherEdit = edits.find((e) => e.file_path === 'other.py');

    // Gap 2: Edit snapshot must keep real @@ hunks and real file_sha256
    expect(modEdit).toBeDefined();
    expect(modEdit?.diff_source).toBe('edit_tool');
    expect(modEdit?.diff_cumulative).toBe(false);
    expect(modEdit?.is_new_file).toBe(false);
    expect(modEdit?.language).toBe('python');
    expect(modEdit?.unified_diff).toContain('@@ ');
    expect(modEdit?.file_sha256).toBe(expectedModHash);

    const findings = events.filter((e) => e.event_type === 'review_finding');
    const resolved = events.filter((e) => e.event_type === 'finding_resolved');
    expect(findings).toHaveLength(2);
    expect(resolved).toHaveLength(1);
    expect(resolved[0]).toMatchObject({
      finding_id: findings[0]?.finding_id,
      status: 'candidate_resolved',
      bad_hunk: 'timeout_s = 0',
    });

    // Gap 1: ClaudeAdapter must preserve outer tool_use_result.bashEditDiff
    expect(otherEdit).toBeDefined();
    expect(otherEdit?.diff_source).toBe('bash_edit_diff');
    expect(otherEdit?.unified_diff).toContain('+a = 2');

    // Code Mode & MCP capture
    expect(
      events.some(
        (e) =>
          e.event_type === 'code_mode_event' &&
          e.source === 'code_mode_exec' &&
          e.guard_decision === 'allow' &&
          e.exit_code === 1
      )
    ).toBe(true);
    expect(events.some((e) => e.event_type === 'mcp_tool_event' && e.mcp_server === 'fondue')).toBe(
      true
    );
  }, 15_000);

  it('meets ingest overhead, bounded rotation, zero secret leaks, and unwritable-path degradation', async () => {
    const dir = await makeTempDir('fr-bench-');
    const logPath = join(dir, FLIGHT_RECORDER_FILE);
    const maxBytes = 32 * 1024;
    const redactions = new Redactions();
    const exactCanary = 'canary-exact-token-999';
    const shapeCanary = 'ghp_canaryTokenShape1234567890abcdef';
    redactions.add(exactCanary);

    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'bench-session',
      provider: 'claude',
      maxBytes,
      redactions,
      gitDiffFallback: false,
    });

    const latenciesMs: number[] = [];
    for (let turn = 0; turn < 50; turn += 1) {
      const turnId = `t-${turn}`;
      for (let i = 0; i < 40; i += 1) {
        const event: ProviderRuntimeEvent = {
          eventId: `e-${turn}-${i}`,
          provider: 'claude',
          sessionId: 'bench-session',
          createdAt: '2026-12-29T07:00:00Z',
          type: 'item.completed',
          turnId,
          item: {
            id: `cmd-${turn}-${i}`,
            type: 'command_execution',
            status: 'completed',
            title: 'echo bench',
            payload: { command: `echo ${exactCanary} ${turn}:${i}`, exitCode: 0 },
            text: `output ${'x'.repeat(200)} ${shapeCanary}`,
          },
        };
        const t0 = performance.now();
        recorder.ingest(event, 'ep-bench');
        latenciesMs.push(performance.now() - t0);
      }
    }
    await recorder.flush();

    latenciesMs.sort((a, b) => a - b);
    const p95Ms = latenciesMs[Math.floor(latenciesMs.length * 0.95)] ?? 0;
    expect(p95Ms).toBeLessThan(2);

    const active = await readFile(logPath, 'utf8');
    const rotated = await readFile(`${logPath}.1`, 'utf8');
    expect(active).not.toContain(exactCanary);
    expect(active).not.toContain(shapeCanary);
    expect(rotated).not.toContain(exactCanary);
    expect(rotated).not.toContain(shapeCanary);

    const activeSize = (await stat(logPath)).size;
    const rotatedSize = (await stat(`${logPath}.1`)).size;
    expect(activeSize + rotatedSize).toBeLessThanOrEqual(maxBytes * 2.5);

    // Unwritable path degrades gracefully without throwing
    const errors: unknown[] = [];
    const badRecorder = new FlightRecorder({
      path: join(logPath, 'nested-under-file.jsonl'),
      sessionId: 'bad-session',
      provider: 'claude',
      gitDiffFallback: false,
      onError: (err) => errors.push(err),
    });
    badRecorder.ingest(
      {
        eventId: 'eb',
        provider: 'claude',
        sessionId: 'bad-session',
        createdAt: '2026-12-29T07:00:00Z',
        type: 'item.completed',
        turnId: 't0',
        item: {
          id: 'c0',
          type: 'command_execution',
          status: 'completed',
          title: 'ls',
          payload: { command: 'ls', exitCode: 0 },
        },
      },
      'ep-bad'
    );
    await badRecorder.flush();
    expect(errors).toHaveLength(1);
  }, 15_000);
});
