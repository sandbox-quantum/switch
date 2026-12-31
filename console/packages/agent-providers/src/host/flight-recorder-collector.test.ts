import { execFileSync } from 'node:child_process';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { FLIGHT_RECORDER_FILE, FlightRecorder } from './flight-recorder';
import {
  type PostSessionDataSource,
  collectPostSessionOutcomes,
  parseHumanPreMergeDiff,
  scanFlightRecorderFileForSecrets,
  scanTextForSecrets,
} from './flight-recorder-collector';

const tempDirs: string[] = [];

async function makeTempDir(): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), 'switch-fr-collector-'));
  tempDirs.push(dir);
  return dir;
}

afterEach(async () => {
  await Promise.all(tempDirs.splice(0).map((d) => rm(d, { recursive: true, force: true })));
});

function initGitRepo(dir: string): void {
  execFileSync('git', ['init'], { cwd: dir });
  execFileSync('git', ['config', 'user.email', 'test@example.com'], { cwd: dir });
  execFileSync('git', ['config', 'user.name', 'Test'], { cwd: dir });
}

describe('flight-recorder-collector', () => {
  it('detects common secrets without echoing them and allows [REDACTED] placeholders', () => {
    const fakeAws = ['AKIA', '1234567890ABCDEF'].join('');
    const fakeGh = ['ghp', 'AbCdEf1234567890GhIjKl'].join('_');
    const fakeAnthropic = ['sk', 'ant', 'api03', 'AbCdEf1234567890GhIjKl'].join('-');
    const fakeOpenAi = ['sk', 'proj', 'AbCdEf1234567890GhIjKlMnOp'].join('-');
    const fakeSlack = ['xoxb', '1234567890', 'abcdefghij'].join('-');
    const fakeStripe = ['sk', 'live', '1234567890ABCDEFGH'].join('_');
    const fakeNpm = ['npm', '1234567890ABCDEFGHIJKLMN'].join('_');
    const fakePypi = ['pypi', 'AbCdEf1234567890GhIjKlMn'].join('-');
    const fakeGoogle = ['AIza', 'A'.repeat(35)].join('');
    const fakeJwt = ['eyJ' + 'A'.repeat(12), 'eyJ' + 'B'.repeat(12), 'C'.repeat(12)].join('.');
    const fakeBearer = ['tok', '1234567890'].join('_');
    const fakeEnv = ['super', 'secret', 'val'].join('_');

    const dirty = [
      fakeAws,
      fakeGh,
      fakeAnthropic,
      fakeOpenAi,
      fakeSlack,
      fakeStripe,
      fakeNpm,
      fakePypi,
      fakeGoogle,
      fakeJwt,
      `Authorization: Bearer ${fakeBearer}`,
      `API_TOKEN=${fakeEnv}`,
    ].join('\n');

    const findings = scanTextForSecrets(dirty);
    const rules = new Set(findings.map((f) => f.rule));
    expect(rules.has('aws_access_key_id')).toBe(true);
    expect(rules.has('github_token')).toBe(true);
    expect(rules.has('anthropic_api_key')).toBe(true);
    expect(rules.has('openai_api_key')).toBe(true);
    expect(rules.has('slack_token')).toBe(true);
    expect(rules.has('stripe_live_key')).toBe(true);
    expect(rules.has('npm_token')).toBe(true);
    expect(rules.has('pypi_token')).toBe(true);
    expect(rules.has('google_api_key')).toBe(true);
    expect(rules.has('jwt')).toBe(true);
    expect(rules.has('bearer_header')).toBe(true);
    expect(rules.has('dotenv_secret_assignment')).toBe(true);

    // Ensure findings never carry raw secret values
    const serialized = JSON.stringify(findings);
    for (const secret of [fakeAws, fakeGh, fakeAnthropic, fakeStripe, fakeJwt, fakeEnv]) {
      expect(serialized).not.toContain(secret);
    }

    const clean = [
      'Authorization: Bearer [REDACTED]',
      'API_TOKEN=[REDACTED]',
      '{"event_type":"turn_summary","outcome":"completed"}',
    ].join('\n');
    expect(scanTextForSecrets(clean)).toEqual([]);
  });

  it('refuses to collect outcomes when flight-recorder.jsonl fails the secret scan', async () => {
    const dir = await makeTempDir();
    const jsonlPath = join(dir, FLIGHT_RECORDER_FILE);
    const fakeAws = ['AKIA', '1234567890ABCDEF'].join('');
    await writeFile(jsonlPath, `{"event_type":"verify_event","command":"echo ${fakeAws}"}\n`);

    const report = await scanFlightRecorderFileForSecrets(jsonlPath);
    expect(report.clean).toBe(false);
    expect(report.findings).toEqual([{ line: 1, rule: 'aws_access_key_id' }]);

    const unusedSource: PostSessionDataSource = {
      findPullRequest: async () => null,
      listReviewComments: async () => [],
      listCheckFailures: async () => [],
      diffCommits: async () => '',
    };
    await expect(
      collectPostSessionOutcomes({
        jsonlPath,
        repoSlug: 'acme/switch',
        dataSource: unusedSource,
      })
    ).rejects.toThrow(/aws_access_key_id/);
  });

  it('joins a real FlightRecorder trace with PR reviews, CI failures, and human pre-merge edits', async () => {
    const repo = await makeTempDir();
    const logDir = await makeTempDir();
    const logPath = join(logDir, FLIGHT_RECORDER_FILE);

    initGitRepo(repo);
    execFileSync('git', ['remote', 'add', 'origin', 'https://github.com/Acme/Switch.git'], {
      cwd: repo,
    });
    await writeFile(join(repo, 'app.py'), 'timeout = 0\n');
    await writeFile(join(repo, 'unrelated.py'), 'x = 1\n');
    execFileSync('git', ['add', '.'], { cwd: repo });
    execFileSync('git', ['commit', '-m', 'base'], { cwd: repo });

    // Agent commit touching app.py
    await writeFile(join(repo, 'app.py'), 'timeout = 10\n');
    execFileSync('git', ['add', 'app.py'], { cwd: repo });
    execFileSync('git', ['commit', '-m', 'agent fix'], { cwd: repo });
    const agentSha = execFileSync('git', ['rev-parse', 'HEAD'], {
      cwd: repo,
      encoding: 'utf8',
    }).trim();

    const recorder = new FlightRecorder({
      path: logPath,
      sessionId: 'sess-join',
      provider: 'claude',
      cwd: repo,
      gitDiffFallback: true,
    });
    recorder.ingest(
      {
        eventId: 'e1',
        provider: 'claude',
        sessionId: 'sess-join',
        createdAt: '2026-12-31T10:00:00Z',
        type: 'item.completed',
        turnId: 't1',
        item: {
          id: 'edit-app',
          type: 'file_change',
          status: 'completed',
          title: 'app.py',
          payload: { file_path: join(repo, 'app.py') },
          text: '--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,1 @@\n-timeout = 0\n+timeout = 10',
        },
      },
      'ep-1'
    );
    recorder.ingest(
      {
        eventId: 'e2',
        provider: 'claude',
        sessionId: 'sess-join',
        createdAt: '2026-12-31T10:00:05Z',
        type: 'item.completed',
        turnId: 't1',
        item: {
          id: 'commit-1',
          type: 'command_execution',
          status: 'completed',
          title: 'git commit',
          payload: { command: 'git commit -m "agent fix"', exitCode: 0 },
          text: 'committed',
        },
      },
      'ep-1'
    );
    await recorder.flush();

    // Human edits both app.py (agent-touched) and unrelated.py before merge
    await writeFile(join(repo, 'app.py'), 'timeout = 30\n');
    await writeFile(join(repo, 'unrelated.py'), 'x = 2\n');
    execFileSync('git', ['add', '.'], { cwd: repo });
    execFileSync('git', ['commit', '-m', 'human tweak before merge'], { cwd: repo });
    const mergeSha = execFileSync('git', ['rev-parse', 'HEAD'], {
      cwd: repo,
      encoding: 'utf8',
    }).trim();

    const fakeEnvVal = ['secret', 'value', '999'].join('_');
    const dataSource: PostSessionDataSource = {
      findPullRequest: async () => ({
        number: 99,
        url: 'https://github.com/Acme/Switch/pull/99',
        state: 'MERGED',
        headRefName: 'fix/timeout',
        headRefOid: agentSha,
        mergeCommitSha: mergeSha,
      }),
      listReviewComments: async () => [
        {
          id: 'rc-1',
          path: 'app.py',
          line: 1,
          body: `Bump timeout to 30\nAPI_TOKEN=${fakeEnvVal}`,
          author: 'reviewer',
          created_at: '2026-12-31T10:05:00Z',
        },
        {
          id: 'rc-2',
          path: 'unrelated.py',
          line: 1,
          body: 'Separate note',
          author: 'reviewer',
          created_at: '2026-12-31T10:06:00Z',
        },
      ],
      listCheckFailures: async () => [
        {
          name: 'pytest',
          conclusion: 'FAILURE',
          path: 'app.py',
          line: 1,
          message: 'timeout assertion failed',
        },
      ],
      diffCommits: async (base, head) =>
        execFileSync('git', ['diff', `${base}..${head}`], { cwd: repo, encoding: 'utf8' }),
    };

    const outcomes = await collectPostSessionOutcomes({
      jsonlPath: logPath,
      repoSlug: 'Acme/Switch',
      dataSource,
    });
    expect(outcomes).toHaveLength(1);
    const outcome = outcomes[0]!;
    expect(outcome).toMatchObject({
      event_type: 'post_session_outcome',
      session_id: 'sess-join',
      pr_number: 99,
      pr_state: 'MERGED',
      agent_last_commit_sha: agentSha,
      merge_commit_sha: mergeSha,
    });
    expect(outcome.review_comments.map((c) => c.overlaps_agent_edit)).toEqual([true, false]);
    expect(outcome.review_comments[0]?.body).not.toContain(fakeEnvVal);
    expect(outcome.review_comments[0]?.body).toContain('API_TOKEN=[REDACTED]');
    expect(outcome.ci_failures[0]?.overlaps_agent_edit).toBe(true);
    expect(outcome.human_pre_merge_edits).toHaveLength(1);
    expect(outcome.human_pre_merge_edits[0]).toMatchObject({
      file_path: 'app.py',
      lines_added: 1,
      lines_removed: 1,
      truncated: false,
    });
    expect(outcome.human_pre_merge_edits[0]?.unified_diff).toContain('-timeout = 10');
    expect(outcome.human_pre_merge_edits[0]?.unified_diff).toContain('+timeout = 30');

    // Direct helper check ignores untouched files
    expect(parseHumanPreMergeDiff('', new Set(['app.py']))).toEqual([]);
  });
});
