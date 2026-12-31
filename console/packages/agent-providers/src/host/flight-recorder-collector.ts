import { spawn } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import {
  FLIGHT_RECORDER_DIFF_LIMIT,
  FLIGHT_RECORDER_SCHEMA_VERSION,
  FLIGHT_RECORDER_SECRET_RULES,
  type FlightRecorderEvent,
  extractPullRequestUrl,
  scrubFlightRecorderSecrets,
} from './flight-recorder';

const GH_TIMEOUT_MS = 15_000;
const GIT_DIFF_TIMEOUT_MS = 10_000;
const SUBPROCESS_MAX_BUFFER = 4 * 1024 * 1024;
const MAX_MESSAGE_SNIPPET = 500;
const MAX_REVIEW_BODY = 2000;

export type SecretScanFinding = {
  line: number;
  rule: string;
};

export type SecretScanReport = {
  clean: boolean;
  findings: SecretScanFinding[];
};

const SECRET_SCAN_RULES: ReadonlyArray<{ rule: string; pattern: RegExp }> =
  FLIGHT_RECORDER_SECRET_RULES.map(({ rule, pattern, scanPattern }) => ({
    rule,
    pattern: scanPattern ?? new RegExp(pattern.source, pattern.flags.replace('g', '')),
  }));

/**
 * Scans raw JSONL text using gitleaks-style token and credential patterns.
 * Findings report only line number and rule name — never the matched secret.
 */
export function scanTextForSecrets(text: string): SecretScanFinding[] {
  const findings: SecretScanFinding[] = [];
  const lines = text.split(/\r?\n/);
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i] ?? '';
    if (!line) continue;
    for (const { rule, pattern } of SECRET_SCAN_RULES) {
      if (pattern.test(line)) {
        findings.push({ line: i + 1, rule });
      }
    }
  }
  return findings;
}

/** Scans a local `flight-recorder.jsonl` file before any cross-machine export or collection. */
export async function scanFlightRecorderFileForSecrets(
  jsonlPath: string
): Promise<SecretScanReport> {
  const content = await readFile(jsonlPath, 'utf8');
  const findings = scanTextForSecrets(content);
  return { clean: findings.length === 0, findings };
}

export type SessionJoinKeys = {
  sessionId: string;
  repoId: string | null;
  branch: string | null;
  baseSha: string | null;
  hasGitPublishEvent: boolean;
  commitShas: string[];
  prUrls: string[];
  prNumbers: number[];
  touchedFiles: string[];
};

const SKIP_PR_LOOKUP_BRANCHES = new Set(['HEAD', 'main', 'master']);
const PR_NOT_FOUND_RE = /Could not resolve to a PullRequest|not found|HTTP 404/i;
const COMMIT_NOT_FOUND_RE = /\b422\b|\b404\b|No commit found/i;

/** Returns candidate PR numbers matching `repoSlug`, excluding URLs pointing at other repositories. */
export function matchingPrNumbersForRepo(keys: SessionJoinKeys, repoSlug: string): number[] {
  const target = repoSlug.toLowerCase();
  const matched = new Set<number>();
  const foreignNumbers = new Set<number>();

  for (const url of keys.prUrls) {
    const parsed = extractPullRequestUrl(url);
    if (!parsed) continue;
    if (parsed.repoSlug.toLowerCase() === target) {
      matched.add(parsed.number);
    } else {
      foreignNumbers.add(parsed.number);
    }
  }
  for (const num of keys.prNumbers) {
    if (!matched.has(num) && !foreignNumbers.has(num)) {
      matched.add(num);
    }
  }
  return [...matched];
}

/** Groups a flight-recorder trace by session and extracts post-session join keys. */
export function extractSessionJoinKeys(events: readonly FlightRecorderEvent[]): SessionJoinKeys[] {
  const bySession = new Map<
    string,
    {
      repoId: string | null;
      branch: string | null;
      baseSha: string | null;
      hasGitPublishEvent: boolean;
      commitShas: Set<string>;
      prUrls: Set<string>;
      prNumbers: Set<number>;
      touchedFiles: Set<string>;
    }
  >();

  const ensure = (sessionId: string) => {
    let entry = bySession.get(sessionId);
    if (!entry) {
      entry = {
        repoId: null,
        branch: null,
        baseSha: null,
        hasGitPublishEvent: false,
        commitShas: new Set(),
        prUrls: new Set(),
        prNumbers: new Set(),
        touchedFiles: new Set(),
      };
      bySession.set(sessionId, entry);
    }
    return entry;
  };

  for (const event of events) {
    const entry = ensure(event.session_id);
    if (event.event_type === 'session_meta') {
      if (event.repo_id) entry.repoId = event.repo_id;
      if (event.branch) entry.branch = event.branch;
      if (event.base_sha) entry.baseSha = event.base_sha;
    } else if (event.event_type === 'git_commit_event') {
      entry.hasGitPublishEvent = true;
      if (event.branch) entry.branch = event.branch;
      if (event.commit_sha) entry.commitShas.add(event.commit_sha);
      if (event.pr_url) entry.prUrls.add(event.pr_url);
      if (event.pr_number !== null) entry.prNumbers.add(event.pr_number);
    } else if (event.event_type === 'edit_snapshot' && !event.diff_cumulative && event.file_path) {
      entry.touchedFiles.add(event.file_path);
    }
  }

  return [...bySession.entries()].map(([sessionId, entry]) => ({
    sessionId,
    repoId: entry.repoId,
    branch: entry.branch,
    baseSha: entry.baseSha,
    hasGitPublishEvent: entry.hasGitPublishEvent,
    commitShas: [...entry.commitShas],
    prUrls: [...entry.prUrls],
    prNumbers: [...entry.prNumbers],
    touchedFiles: [...entry.touchedFiles].sort(),
  }));
}

export type PostSessionPrInfo = {
  number: number;
  url: string;
  state: string;
  headRefName: string | null;
  headRefOid: string | null;
  mergeCommitSha: string | null;
};

export type PostSessionReviewComment = {
  id: string;
  path: string | null;
  line: number | null;
  body: string;
  author: string | null;
  created_at: string | null;
  overlaps_agent_edit: boolean;
};

export type PostSessionCiFailure = {
  name: string;
  conclusion: string;
  path: string | null;
  line: number | null;
  message: string;
  overlaps_agent_edit: boolean;
};

export type PostSessionHumanEdit = {
  file_path: string;
  lines_added: number;
  lines_removed: number;
  unified_diff: string;
  truncated: boolean;
};

export type PostSessionOutcome = {
  schema_version: typeof FLIGHT_RECORDER_SCHEMA_VERSION;
  event_type: 'post_session_outcome';
  collected_at: string;
  session_id: string;
  repo_id: string | null;
  branch: string | null;
  pr_number: number | null;
  pr_url: string | null;
  pr_state: string | null;
  agent_last_commit_sha: string | null;
  pr_head_sha: string | null;
  merge_commit_sha: string | null;
  review_comments: PostSessionReviewComment[];
  ci_failures: PostSessionCiFailure[];
  human_pre_merge_edits: PostSessionHumanEdit[];
  errors: string[];
};

export interface PostSessionDataSource {
  findPullRequest(repoSlug: string, keys: SessionJoinKeys): Promise<PostSessionPrInfo | null>;
  listReviewComments(
    repoSlug: string,
    prNumber: number
  ): Promise<Array<Omit<PostSessionReviewComment, 'overlaps_agent_edit'>>>;
  listCheckFailures(
    repoSlug: string,
    prNumber: number
  ): Promise<Array<Omit<PostSessionCiFailure, 'overlaps_agent_edit'>>>;
  diffCommits(baseSha: string, headSha: string, paths: readonly string[]): Promise<string>;
}

const DIFF_GIT_HEADER_RE = /^diff --git a\/(.+?) b\/(.+?)$/;

function clipUtf8Text(text: string, limit: number): { text: string; truncated: boolean } {
  const bytes = Buffer.from(text, 'utf8');
  if (bytes.length <= limit) return { text, truncated: false };
  return { text: bytes.subarray(0, limit).toString('utf8'), truncated: true };
}

/**
 * Splits a multi-file unified `git diff` into per-file pre-merge human edits,
 * keeping only files touched by the agent, scrubbing secrets, and clipping size.
 */
export function parseHumanPreMergeDiff(
  unifiedDiff: string,
  touchedFiles: ReadonlySet<string>
): PostSessionHumanEdit[] {
  if (!unifiedDiff.trim() || touchedFiles.size === 0) return [];
  const sections: Array<{ filePath: string; lines: string[] }> = [];
  let current: { filePath: string; lines: string[] } | null = null;

  for (const line of unifiedDiff.split(/\r?\n/)) {
    const header = DIFF_GIT_HEADER_RE.exec(line);
    if (header?.[2]) {
      if (current) sections.push(current);
      current = { filePath: header[2].replaceAll('\\', '/'), lines: [line] };
      continue;
    }
    if (current) current.lines.push(line);
  }
  if (current) sections.push(current);

  const edits: PostSessionHumanEdit[] = [];
  for (const section of sections) {
    if (!touchedFiles.has(section.filePath)) continue;
    let linesAdded = 0;
    let linesRemoved = 0;
    for (const line of section.lines) {
      if (line.startsWith('+++') || line.startsWith('---')) continue;
      if (line.startsWith('+')) linesAdded += 1;
      else if (line.startsWith('-')) linesRemoved += 1;
    }
    const scrubbed = scrubFlightRecorderSecrets(section.lines.join('\n'));
    const clipped = clipUtf8Text(scrubbed, FLIGHT_RECORDER_DIFF_LIMIT);
    edits.push({
      file_path: section.filePath,
      lines_added: linesAdded,
      lines_removed: linesRemoved,
      unified_diff: clipped.text,
      truncated: clipped.truncated,
    });
  }
  return edits;
}

function formatError(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * Joins local `flight-recorder.jsonl` traces with post-session PR reviews,
 * CI failures, and human pre-merge edits. Fails loudly if the trace or any
 * produced outcome fails the secret scan unless `requireCleanSecretScan` is
 * explicitly set to `false`.
 */
export async function collectPostSessionOutcomes(options: {
  jsonlPath: string;
  repoSlug: string;
  dataSource: PostSessionDataSource;
  requireCleanSecretScan?: boolean;
  onWarning?: (message: string) => void;
}): Promise<PostSessionOutcome[]> {
  const warn = options.onWarning ?? ((message: string) => console.warn(message));
  const checkSecrets = options.requireCleanSecretScan !== false;

  if (checkSecrets) {
    const report = await scanFlightRecorderFileForSecrets(options.jsonlPath);
    if (!report.clean) {
      const detail = report.findings
        .slice(0, 10)
        .map((f) => `line ${f.line} (${f.rule})`)
        .join(', ');
      throw new Error(
        `Refusing to collect outcomes from ${options.jsonlPath}: secret scan found ${report.findings.length} potential secret(s): ${detail}`
      );
    }
  }

  const raw = await readFile(options.jsonlPath, 'utf8');
  const lines = raw.split(/\r?\n/);
  while (lines.length > 0 && lines.at(-1) === '') lines.pop();

  const events: FlightRecorderEvent[] = [];
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i] ?? '';
    if (!line.trim()) continue;
    try {
      events.push(JSON.parse(line) as FlightRecorderEvent);
    } catch (error: unknown) {
      if (i === lines.length - 1) {
        warn(
          `flight-recorder-collector: ignoring truncated final JSONL line ${i + 1} in ${options.jsonlPath}: ${formatError(error)}`
        );
        break;
      }
      throw new Error(
        `Failed to parse JSONL line ${i + 1} in ${options.jsonlPath}: ${formatError(error)}`
      );
    }
  }

  const sessions = extractSessionJoinKeys(events);
  const outcomes: PostSessionOutcome[] = [];
  const collectedAt = new Date().toISOString();

  const finalizeOutcome = (outcome: PostSessionOutcome): PostSessionOutcome => {
    const scrubbed = scrubFlightRecorderSecrets(outcome);
    if (checkSecrets) {
      const findings = scanTextForSecrets(JSON.stringify(scrubbed));
      if (findings.length > 0) {
        const rules = [...new Set(findings.map((f) => f.rule))].join(', ');
        throw new Error(
          `Refusing to emit outcome for session ${outcome.session_id}: secret scan found potential secret(s): ${rules}`
        );
      }
    }
    return scrubbed;
  };

  for (const keys of sessions) {
    const agentLastCommitSha = keys.commitShas.at(-1) ?? null;
    const sessionErrors: string[] = [];

    let pr: PostSessionPrInfo | null;
    try {
      pr = await options.dataSource.findPullRequest(options.repoSlug, keys);
    } catch (error: unknown) {
      const message = `findPullRequest failed: ${formatError(error)}`;
      sessionErrors.push(message);
      warn(`flight-recorder-collector: session ${keys.sessionId}: ${message}`);
      outcomes.push(
        finalizeOutcome({
          schema_version: FLIGHT_RECORDER_SCHEMA_VERSION,
          event_type: 'post_session_outcome',
          collected_at: collectedAt,
          session_id: keys.sessionId,
          repo_id: keys.repoId,
          branch: keys.branch,
          pr_number: null,
          pr_url: null,
          pr_state: null,
          agent_last_commit_sha: agentLastCommitSha,
          pr_head_sha: null,
          merge_commit_sha: null,
          review_comments: [],
          ci_failures: [],
          human_pre_merge_edits: [],
          errors: sessionErrors,
        })
      );
      continue;
    }
    if (!pr) continue;

    const touchedSet = new Set(keys.touchedFiles);
    let reviewRaw: Array<Omit<PostSessionReviewComment, 'overlaps_agent_edit'>> = [];
    let ciRaw: Array<Omit<PostSessionCiFailure, 'overlaps_agent_edit'>> = [];

    const [reviewResult, ciResult] = await Promise.allSettled([
      options.dataSource.listReviewComments(options.repoSlug, pr.number),
      options.dataSource.listCheckFailures(options.repoSlug, pr.number),
    ]);

    if (reviewResult.status === 'fulfilled') {
      reviewRaw = reviewResult.value;
    } else {
      const message = `listReviewComments failed for PR #${pr.number}: ${formatError(reviewResult.reason)}`;
      sessionErrors.push(message);
      warn(`flight-recorder-collector: session ${keys.sessionId}: ${message}`);
    }

    if (ciResult.status === 'fulfilled') {
      ciRaw = ciResult.value;
    } else {
      const message = `listCheckFailures failed for PR #${pr.number}: ${formatError(ciResult.reason)}`;
      sessionErrors.push(message);
      warn(`flight-recorder-collector: session ${keys.sessionId}: ${message}`);
    }

    const reviewComments: PostSessionReviewComment[] = reviewRaw.map((comment) => ({
      ...comment,
      body: scrubFlightRecorderSecrets(comment.body).slice(0, MAX_REVIEW_BODY),
      overlaps_agent_edit: comment.path !== null && touchedSet.has(comment.path),
    }));

    const ciFailures: PostSessionCiFailure[] = ciRaw.map((failure) => ({
      ...failure,
      message: scrubFlightRecorderSecrets(failure.message).slice(0, MAX_MESSAGE_SNIPPET),
      overlaps_agent_edit: failure.path !== null && touchedSet.has(failure.path),
    }));

    let humanPreMergeEdits: PostSessionHumanEdit[] = [];
    if (
      agentLastCommitSha &&
      pr.headRefOid &&
      !pr.headRefOid.startsWith(agentLastCommitSha) &&
      keys.touchedFiles.length > 0
    ) {
      try {
        const diffText = await options.dataSource.diffCommits(
          agentLastCommitSha,
          pr.headRefOid,
          keys.touchedFiles
        );
        humanPreMergeEdits = parseHumanPreMergeDiff(diffText, touchedSet);
      } catch (error: unknown) {
        const message = `diffCommits failed for ${agentLastCommitSha}..${pr.headRefOid}: ${formatError(error)}`;
        sessionErrors.push(message);
        warn(`flight-recorder-collector: session ${keys.sessionId}: ${message}`);
      }
    }

    outcomes.push(
      finalizeOutcome({
        schema_version: FLIGHT_RECORDER_SCHEMA_VERSION,
        event_type: 'post_session_outcome',
        collected_at: collectedAt,
        session_id: keys.sessionId,
        repo_id: keys.repoId,
        branch: keys.branch ?? pr.headRefName,
        pr_number: pr.number,
        pr_url: pr.url,
        pr_state: pr.state,
        agent_last_commit_sha: agentLastCommitSha,
        pr_head_sha: pr.headRefOid,
        merge_commit_sha: pr.mergeCommitSha,
        review_comments: reviewComments,
        ci_failures: ciFailures,
        human_pre_merge_edits: humanPreMergeEdits,
        errors: sessionErrors,
      })
    );
  }

  return outcomes;
}

function runSubprocess(
  command: string,
  args: readonly string[],
  cwd: string,
  timeoutMs: number
): Promise<string> {
  return new Promise((resolvePromise, rejectPromise) => {
    let settled = false;
    let stdoutBytes = 0;
    const stdoutChunks: Buffer[] = [];
    const stderrChunks: Buffer[] = [];

    const finishErr = (err: Error) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      rejectPromise(err);
    };
    const finishOk = (out: string) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolvePromise(out);
    };

    const child = spawn(command, [...args], { cwd, stdio: ['ignore', 'pipe', 'pipe'] });
    const timer = setTimeout(() => {
      child.kill();
      finishErr(new Error(`${command} ${args[0] ?? ''} timed out after ${timeoutMs}ms`));
    }, timeoutMs);

    child.stdout?.on('data', (chunk: Buffer) => {
      stdoutBytes += chunk.length;
      if (stdoutBytes > SUBPROCESS_MAX_BUFFER) {
        child.kill();
        finishErr(
          new Error(`${command} ${args[0] ?? ''} output exceeded ${SUBPROCESS_MAX_BUFFER} bytes`)
        );
        return;
      }
      stdoutChunks.push(chunk);
    });
    child.stderr?.on('data', (chunk: Buffer) => {
      if (Buffer.concat(stderrChunks).length < 4096) stderrChunks.push(chunk);
    });
    child.once('error', (err) => finishErr(err));
    child.once('close', (code) => {
      if (code !== 0) {
        const stderrText = Buffer.concat(stderrChunks).toString('utf8').trim();
        finishErr(
          new Error(
            `${command} ${args.join(' ')} exited with code ${String(code)}${stderrText ? `: ${stderrText}` : ''}`
          )
        );
        return;
      }
      finishOk(Buffer.concat(stdoutChunks).toString('utf8'));
    });
  });
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** Extracts failing checks from both `CheckRun` and legacy `StatusContext` rollup entries. */
export function parseStatusCheckRollupFailures(
  rollup: readonly unknown[]
): Array<Omit<PostSessionCiFailure, 'overlaps_agent_edit'>> {
  const failures: Array<Omit<PostSessionCiFailure, 'overlaps_agent_edit'>> = [];
  for (const check of rollup) {
    if (!isRecord(check)) continue;
    if (typeof check.conclusion === 'string' && check.conclusion.length > 0) {
      const conclusion = check.conclusion.toUpperCase();
      if (conclusion === 'FAILURE' || conclusion === 'TIMED_OUT' || conclusion === 'CANCELLED') {
        failures.push({
          name: typeof check.name === 'string' ? check.name : 'unknown',
          conclusion,
          path: null,
          line: null,
          message:
            typeof check.detailsUrl === 'string' && check.detailsUrl.length > 0
              ? check.detailsUrl
              : conclusion,
        });
      }
      continue;
    }
    if (typeof check.state === 'string' && check.state.length > 0) {
      const state = check.state.toUpperCase();
      if (state === 'FAILURE' || state === 'ERROR') {
        const message =
          (typeof check.targetUrl === 'string' && check.targetUrl.length > 0 && check.targetUrl) ||
          (typeof check.description === 'string' &&
            check.description.length > 0 &&
            check.description) ||
          state;
        failures.push({
          name: typeof check.context === 'string' ? check.context : 'unknown',
          conclusion: state,
          path: null,
          line: null,
          message,
        });
      }
    }
  }
  return failures;
}

/** `PostSessionDataSource` backed by the local `gh` and `git` CLIs. */
export function createGhCliDataSource(options: {
  cwd: string;
  onWarning?: (message: string) => void;
}): PostSessionDataSource {
  const { cwd } = options;
  const warn = options.onWarning ?? ((message: string) => console.warn(message));

  const fetchPrBySelector = async (
    repoSlug: string,
    selector: string
  ): Promise<PostSessionPrInfo | null> => {
    const raw = await runSubprocess(
      'gh',
      [
        'pr',
        'view',
        selector,
        '--repo',
        repoSlug,
        '--json',
        'number,url,state,headRefName,headRefOid,mergeCommit',
      ],
      cwd,
      GH_TIMEOUT_MS
    );
    const parsed: unknown = JSON.parse(raw);
    if (!isRecord(parsed) || typeof parsed.number !== 'number' || typeof parsed.url !== 'string') {
      return null;
    }
    const mergeCommit = isRecord(parsed.mergeCommit) ? parsed.mergeCommit : null;
    return {
      number: parsed.number,
      url: parsed.url,
      state: typeof parsed.state === 'string' ? parsed.state : 'UNKNOWN',
      headRefName: typeof parsed.headRefName === 'string' ? parsed.headRefName : null,
      headRefOid: typeof parsed.headRefOid === 'string' ? parsed.headRefOid : null,
      mergeCommitSha: typeof mergeCommit?.oid === 'string' ? mergeCommit.oid : null,
    };
  };

  return {
    async findPullRequest(repoSlug, keys) {
      for (const prNumber of matchingPrNumbersForRepo(keys, repoSlug)) {
        try {
          const found = await fetchPrBySelector(repoSlug, String(prNumber));
          if (found) return found;
        } catch (error: unknown) {
          const msg = formatError(error);
          if (PR_NOT_FOUND_RE.test(msg)) {
            warn(
              `flight-recorder-collector: PR #${prNumber} not found in ${repoSlug}, trying next candidate`
            );
            continue;
          }
          throw error;
        }
      }
      if (keys.hasGitPublishEvent && keys.branch && !SKIP_PR_LOOKUP_BRANCHES.has(keys.branch)) {
        const listRaw = await runSubprocess(
          'gh',
          [
            'pr',
            'list',
            '--repo',
            repoSlug,
            '--head',
            keys.branch,
            '--state',
            'all',
            '--limit',
            '1',
            '--json',
            'number,url,state,headRefName,headRefOid,mergeCommit',
          ],
          cwd,
          GH_TIMEOUT_MS
        );
        const list: unknown = JSON.parse(listRaw);
        if (Array.isArray(list) && list.length > 0 && isRecord(list[0])) {
          const item = list[0];
          const mergeCommit = isRecord(item.mergeCommit) ? item.mergeCommit : null;
          if (typeof item.number === 'number' && typeof item.url === 'string') {
            return {
              number: item.number,
              url: item.url,
              state: typeof item.state === 'string' ? item.state : 'UNKNOWN',
              headRefName: typeof item.headRefName === 'string' ? item.headRefName : null,
              headRefOid: typeof item.headRefOid === 'string' ? item.headRefOid : null,
              mergeCommitSha: typeof mergeCommit?.oid === 'string' ? mergeCommit.oid : null,
            };
          }
        }
      }
      for (const sha of [...keys.commitShas].reverse()) {
        let apiRaw: string;
        try {
          apiRaw = await runSubprocess(
            'gh',
            ['api', `repos/${repoSlug}/commits/${sha}/pulls`],
            cwd,
            GH_TIMEOUT_MS
          );
        } catch (error: unknown) {
          const msg = formatError(error);
          if (COMMIT_NOT_FOUND_RE.test(msg)) {
            warn(
              `flight-recorder-collector: commit ${sha} not found in ${repoSlug}, trying earlier commit`
            );
            continue;
          }
          throw error;
        }
        const pulls: unknown = JSON.parse(apiRaw);
        if (Array.isArray(pulls) && pulls.length > 0 && isRecord(pulls[0])) {
          const num = pulls[0].number;
          if (typeof num === 'number') {
            const found = await fetchPrBySelector(repoSlug, String(num));
            if (found) return found;
          }
        }
      }
      return null;
    },

    async listReviewComments(repoSlug, prNumber) {
      const raw = await runSubprocess(
        'gh',
        ['api', '--paginate', '--slurp', `repos/${repoSlug}/pulls/${prNumber}/comments`],
        cwd,
        GH_TIMEOUT_MS
      );
      const parsed: unknown = JSON.parse(raw);
      if (!Array.isArray(parsed)) return [];
      const items = parsed.flatMap((entry) => (Array.isArray(entry) ? entry : [entry]));
      return items.filter(isRecord).map((c) => {
        const user = isRecord(c.user) ? c.user : null;
        return {
          id: String(c.id ?? ''),
          path: typeof c.path === 'string' ? c.path : null,
          line:
            typeof c.line === 'number'
              ? c.line
              : typeof c.original_line === 'number'
                ? c.original_line
                : null,
          body: typeof c.body === 'string' ? c.body : '',
          author: typeof user?.login === 'string' ? user.login : null,
          created_at: typeof c.created_at === 'string' ? c.created_at : null,
        };
      });
    },

    async listCheckFailures(repoSlug, prNumber) {
      const raw = await runSubprocess(
        'gh',
        ['pr', 'view', String(prNumber), '--repo', repoSlug, '--json', 'statusCheckRollup'],
        cwd,
        GH_TIMEOUT_MS
      );
      const parsed: unknown = JSON.parse(raw);
      if (!isRecord(parsed) || !Array.isArray(parsed.statusCheckRollup)) return [];
      return parseStatusCheckRollupFailures(parsed.statusCheckRollup);
    },

    async diffCommits(baseSha, headSha, paths) {
      const args = ['diff', `${baseSha}..${headSha}`, '--', ...paths];
      return runSubprocess('git', args, cwd, GIT_DIFF_TIMEOUT_MS);
    },
  };
}
