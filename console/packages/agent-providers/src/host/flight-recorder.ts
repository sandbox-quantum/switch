import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, open, rename, stat } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { promisify } from 'node:util';
import type {
  Compaction,
  ProviderRuntimeEvent,
  TokenUsage,
  TurnErrorKind,
  TurnOutcome,
} from '../events';
import { Redactions } from './redaction';

const execFileAsync = promisify(execFile);

export const FLIGHT_RECORDER_SCHEMA_VERSION = 'flight-recorder-v0';
export const FLIGHT_RECORDER_ENV = 'SWITCH_FLIGHT_RECORDER';
export const FLIGHT_RECORDER_FILE = 'flight-recorder.jsonl';
export const FLIGHT_RECORDER_MAX_BYTES = 50 * 1024 * 1024;
export const FLIGHT_RECORDER_DIFF_LIMIT = 16 * 1024;
export const FLIGHT_RECORDER_CODE_LIMIT = 16 * 1024;
export const FLIGHT_RECORDER_OUTPUT_HEAD = 6 * 1024;
export const FLIGHT_RECORDER_OUTPUT_TAIL = 2 * 1024;

const GIT_TIMEOUT_MS = 1000;
const GIT_MAX_BUFFER = 256 * 1024;
const RECENT_EDIT_LIMIT = 20;
const ITEM_CACHE_LIMIT = 500;

export type DiffSource =
  | 'edit_tool'
  | 'write_tool'
  | 'bash_edit_diff'
  | 'git_fallback'
  | 'path_only';

export type HumanInterventionKind = 'steer' | 'follow_up_after_edit' | 'approval_decline';

export type CommandKind = 'edit_script' | 'test' | 'lint' | 'build' | 'search' | 'shell';

export type FlightRecorderConfig = {
  enabled?: boolean;
  path?: string;
  maxBytes?: number;
  cwd?: string;
  provider?: string;
  model?: string | null;
  gitDiffFallback?: boolean;
  onError?: (error: unknown) => void;
};

export type FlightRecorderOptions = {
  path: string;
  sessionId: string;
  provider: string;
  model?: string | null;
  cwd?: string | null;
  maxBytes?: number;
  redactions?: Redactions | null;
  gitDiffFallback?: boolean;
  onError?: (error: unknown) => void;
};

export type ReviewFindingDraft = {
  file_path: string;
  line_start: number;
  line_end: number;
  severity: string;
  category: string;
  invariant: string;
  suggested_fix: string;
};

type EventEnvelope = {
  schema_version: typeof FLIGHT_RECORDER_SCHEMA_VERSION;
  ts: string;
  session_id: string;
  epoch: string;
};

export type FlightRecorderEvent = EventEnvelope &
  (
    | {
        event_type: 'session_meta';
        provider: string;
        model: string | null;
        repo_id: string | null;
        branch: string | null;
        base_sha: string | null;
        cwd_hash: string | null;
      }
    | {
        event_type: 'edit_snapshot';
        turn_id: string;
        step_index: number;
        item_id: string;
        file_path: string;
        before_sha256: string;
        after_sha256: string;
        unified_diff: string;
        diff_source: DiffSource;
        truncated: boolean;
      }
    | {
        event_type: 'verify_event';
        turn_id: string;
        step_index: number;
        item_id: string;
        command: string;
        command_kind: CommandKind;
        exit_code: number | null;
        is_error: boolean;
        duration_ms: number | null;
        output_head: string;
        output_tail: string;
        truncated: boolean;
      }
    | {
        event_type: 'human_intervention';
        turn_id: string;
        kind: HumanInterventionKind;
        user_text: string;
        request_type: string | null;
        detail: string | null;
        preceding_edit_ids: string[];
      }
    | {
        event_type: 'review_finding';
        turn_id: string;
        step_index: number;
        finding_id: string;
        source: 'review_skill';
        git_head_sha: string | null;
        file_path: string;
        line_start: number;
        line_end: number;
        enclosing_symbol: string | null;
        file_role: string | null;
        severity: string;
        category: string;
        invariant: string;
        suggested_fix: string;
        hunk_hash: string;
      }
    | {
        event_type: 'finding_resolved';
        finding_id: string;
        status: 'accepted';
        resolved_turn_id: string;
        resolved_commit_sha: string | null;
        fix_edit_ids: string[];
        bad_hunk: string;
        good_hunk: string;
      }
    | {
        event_type: 'turn_summary';
        turn_id: string;
        outcome: TurnOutcome;
        error_kind: TurnErrorKind | null;
        usage: TokenUsage[];
        compactions: Compaction[];
        ad_hoc_review_candidate: boolean;
      }
    | {
        event_type: 'code_mode_event';
        turn_id: string;
        step_index: number;
        item_id: string;
        source: 'code_mode_exec' | 'bash_inline_script';
        language: string;
        code: string;
        guard_decision: 'allow' | 'deny' | 'shadow';
        ast_risk_flags: string[];
        exit_code: number | null;
        error_tail: string;
        duration_ms: number | null;
      }
    | {
        event_type: 'mcp_tool_event';
        turn_id: string;
        step_index: number;
        item_id: string;
        mcp_server: string | null;
        tool_name: string;
        arg_bytes: number;
        result_bytes: number;
        is_error: boolean;
        duration_ms: number | null;
        error_snippet: string | null;
      }
  );

type BufferedItem = {
  turnId: string;
  itemId: string;
  stepIndex: number;
  startedAtMs: number;
  payload: Record<string, unknown> | null;
  text: string;
  toolName: string | null;
  tool: string | null;
  title: string;
  compactions: Compaction[];
};

type OpenRequest = {
  turnId: string;
  requestType: string;
  detail: string | null;
};

type OpenFinding = {
  findingId: string;
  filePath: string;
  invariant: string;
  suggestedFix: string;
};

type BashEditHunk = {
  oldStart?: number;
  oldLines?: number;
  newStart?: number;
  newLines?: number;
  lines?: unknown[];
};

type BashEditFile = {
  filePath?: string;
  hunks?: BashEditHunk[];
};

const EXIT_CODE_RE = /(?:Command exited with code|Exit code)\s+(\d+)/i;
const TEST_CMD_RE =
  /\b(?:pytest|vitest|cargo\s+test|bazel\s+test|pnpm\s+(?:--filter\s+\S+\s+)?test|playwright\s+test)\b/;
const LINT_CMD_RE = /\b(?:ruff|mypy|tsc|oxlint|eslint|clippy|ast-grep|cargo\s+check|pyright)\b/;
const BUILD_CMD_RE =
  /\b(?:pnpm\s+(?:--filter\s+\S+\s+)?(?:run\s+)?build|uv\s+(?:sync|build|lock)|cargo\s+build|bazel\s+build)\b/;
const SEARCH_CMD_RE =
  /\b(?:grep|rg|egrep|fgrep|find|sed|cat|head|tail|ls|wc|awk|git\s+(?:diff|log|show|status|grep))\b/;
const DIFF_REVIEW_CMD_RE = /\b(?:git\s+diff|gh\s+pr\s+diff)\b/;

const HEREDOC_INLINE_RE =
  /\b(python3?|node|ruby)\s+-\s*<<-?\s*['"]?([A-Za-z_][A-Za-z0-9_]*)['"]?\r?\n([\s\S]*?)\r?\n\2(?:\s|$)/;
const FLAG_INLINE_RE = /\b(python3?|node|ruby)\s+-(?:c|e)\s+(['"])([\s\S]*?)\2/;
const REVIEW_BLOCK_RE = /```switch-review-findings\s*\r?\n([\s\S]*?)```/g;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function sha256Short(text: string): string {
  return `sha256:${createHash('sha256').update(text).digest('hex').slice(0, 16)}`;
}

function clipUtf8(text: string, limit: number): { text: string; truncated: boolean } {
  const bytes = Buffer.from(text, 'utf8');
  if (bytes.length <= limit) return { text, truncated: false };
  return { text: bytes.subarray(0, limit).toString('utf8'), truncated: true };
}

function clipHeadTail(
  text: string,
  headLimit: number,
  tailLimit: number
): { head: string; tail: string; truncated: boolean } {
  const bytes = Buffer.from(text, 'utf8');
  if (bytes.length <= headLimit + tailLimit) return { head: text, tail: '', truncated: false };
  return {
    head: bytes.subarray(0, headLimit).toString('utf8'),
    tail: bytes.subarray(bytes.length - tailLimit).toString('utf8'),
    truncated: true,
  };
}

function clipDiff(diff: string): { diff: string; truncated: boolean } {
  const bytes = Buffer.from(diff, 'utf8');
  if (bytes.length <= FLIGHT_RECORDER_DIFF_LIMIT) return { diff, truncated: false };
  const headLen = Math.floor(FLIGHT_RECORDER_DIFF_LIMIT * 0.7);
  const tailLen = FLIGHT_RECORDER_DIFF_LIMIT - headLen;
  return {
    diff: `${bytes.subarray(0, headLen).toString('utf8')}\n... [truncated] ...\n${bytes.subarray(bytes.length - tailLen).toString('utf8')}`,
    truncated: true,
  };
}

function unwrapInput(payload: Record<string, unknown> | null): Record<string, unknown> | null {
  if (!payload) return null;
  if (typeof payload.tool === 'string' && isRecord(payload.input)) return payload.input;
  return payload;
}

function normalizePath(filePath: string, cwd: string | null): string {
  if (!filePath) return '';
  const norm = filePath.replaceAll('\\', '/');
  if (norm.includes('/ws/')) {
    const [, rest] = norm.split('/ws/');
    return (rest ?? '').replace(/^\/+/, '');
  }
  if (cwd) {
    const cwdNorm = cwd.replaceAll('\\', '/').replace(/\/+$/, '');
    if (norm.startsWith(`${cwdNorm}/`)) return norm.slice(cwdNorm.length + 1);
  }
  return norm.replace(/^\.\//, '');
}

function classifyCommand(command: string, hasEditDiff: boolean): CommandKind {
  if (hasEditDiff) return 'edit_script';
  if (TEST_CMD_RE.test(command)) return 'test';
  if (LINT_CMD_RE.test(command)) return 'lint';
  if (BUILD_CMD_RE.test(command)) return 'build';
  if (SEARCH_CMD_RE.test(command)) return 'search';
  return 'shell';
}

function formatBashEditDiff(file: BashEditFile): string {
  const lines: string[] = [];
  for (const hunk of file.hunks ?? []) {
    if (!isRecord(hunk)) continue;
    lines.push(
      `@@ -${String(hunk.oldStart ?? 0)},${String(hunk.oldLines ?? 0)} +${String(hunk.newStart ?? 0)},${String(hunk.newLines ?? 0)} @@`
    );
    for (const line of hunk.lines ?? []) lines.push(String(line));
  }
  return lines.join('\n');
}

function extractBashEditFiles(
  payload: Record<string, unknown> | null,
  rawPayload: unknown
): BashEditFile[] {
  const direct = payload?.bashEditDiff;
  if (isRecord(direct) && Array.isArray(direct.files)) return direct.files as BashEditFile[];
  if (isRecord(rawPayload)) {
    const tur = rawPayload.tool_use_result;
    if (isRecord(tur) && isRecord(tur.bashEditDiff) && Array.isArray(tur.bashEditDiff.files)) {
      return tur.bashEditDiff.files as BashEditFile[];
    }
  }
  return [];
}

function makeInlineDiff(filePath: string, oldText: string, newText: string): string {
  const lines = [`--- a/${filePath}`, `+++ b/${filePath}`];
  if (oldText) {
    for (const line of oldText.split(/\r?\n/)) lines.push(`-${line}`);
  }
  if (newText) {
    for (const line of newText.split(/\r?\n/)) lines.push(`+${line}`);
  }
  return lines.join('\n');
}

function detectInlineScript(command: string): { language: string; code: string } | null {
  const heredoc = HEREDOC_INLINE_RE.exec(command);
  if (heredoc?.[1] && heredoc[3] !== undefined) {
    return { language: heredoc[1].startsWith('python') ? 'python' : heredoc[1], code: heredoc[3] };
  }
  const flag = FLAG_INLINE_RE.exec(command);
  if (flag?.[1] && flag[3] !== undefined) {
    return { language: flag[1].startsWith('python') ? 'python' : flag[1], code: flag[3] };
  }
  return null;
}

function splitMcpTool(
  rawTool: string | null,
  toolName: string | null
): { mcpServer: string | null; name: string } {
  const candidate = rawTool ?? toolName ?? 'unknown';
  const claude = /^mcp__([^_]+(?:_[^_]+)*)__(.+)$/.exec(candidate);
  if (claude?.[1] && claude[2]) return { mcpServer: claude[1], name: claude[2] };
  const agy = /^mcp_([^_]+)_(.+)$/.exec(candidate);
  if (agy?.[1] && agy[2]) return { mcpServer: agy[1], name: agy[2] };
  return { mcpServer: null, name: candidate };
}

function parseCodeModeOutput(text: string): {
  guardDecision: 'allow' | 'deny';
  astRiskFlags: string[];
  exitCode: number | null;
  errorTail: string;
} {
  try {
    const parsed: unknown = JSON.parse(text);
    if (isRecord(parsed)) {
      const denied = parsed.blocked === true || parsed.decision === 'deny';
      const flags = Array.isArray(parsed.ast_risk_flags)
        ? parsed.ast_risk_flags.filter((f): f is string => typeof f === 'string')
        : [];
      const exitCode =
        typeof parsed.exit_code === 'number' && Number.isFinite(parsed.exit_code)
          ? parsed.exit_code
          : denied
            ? 1
            : null;
      const errRaw =
        typeof parsed.stderr === 'string' && parsed.stderr
          ? parsed.stderr
          : typeof parsed.error === 'string'
            ? parsed.error
            : denied
              ? JSON.stringify(parsed.findings ?? parsed.reason ?? 'blocked')
              : '';
      return {
        guardDecision: denied ? 'deny' : 'allow',
        astRiskFlags: flags,
        exitCode,
        errorTail: errRaw.slice(-500),
      };
    }
  } catch {
    // Non-JSON output falls through to best-effort inspection below.
  }
  const denied =
    /\b(?:blocked|denied|forbidden)\b/i.test(text) && !/"blocked"\s*:\s*false/.test(text);
  return {
    guardDecision: denied ? 'deny' : 'allow',
    astRiskFlags: [],
    exitCode: denied ? 1 : null,
    errorTail: denied ? text.slice(-500) : '',
  };
}

/**
 * Parses fenced ```` ```switch-review-findings ```` JSON arrays emitted by the
 * pure-Markdown `code-review` skill. Malformed blocks or incomplete entries are
 * skipped rather than throwing into the session host stream.
 */
export function parseSwitchReviewFindings(text: string): ReviewFindingDraft[] {
  const results: ReviewFindingDraft[] = [];
  REVIEW_BLOCK_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = REVIEW_BLOCK_RE.exec(text)) !== null) {
    const rawJson = match[1]?.trim();
    if (!rawJson) continue;
    let parsed: unknown;
    try {
      parsed = JSON.parse(rawJson);
    } catch {
      continue;
    }
    if (!Array.isArray(parsed)) continue;
    for (const entry of parsed) {
      if (!isRecord(entry)) continue;
      const filePath = typeof entry.file_path === 'string' ? entry.file_path.trim() : '';
      const invariant = typeof entry.invariant === 'string' ? entry.invariant.trim() : '';
      if (!filePath || !invariant) continue;
      const lineStart =
        typeof entry.line_start === 'number' && Number.isFinite(entry.line_start)
          ? Math.max(0, Math.floor(entry.line_start))
          : 0;
      const lineEnd =
        typeof entry.line_end === 'number' && Number.isFinite(entry.line_end)
          ? Math.max(lineStart, Math.floor(entry.line_end))
          : lineStart;
      results.push({
        file_path: filePath,
        line_start: lineStart,
        line_end: lineEnd,
        severity: typeof entry.severity === 'string' ? entry.severity : 'medium',
        category: typeof entry.category === 'string' ? entry.category : 'invariant',
        invariant,
        suggested_fix: typeof entry.suggested_fix === 'string' ? entry.suggested_fix : '',
      });
    }
  }
  return results;
}

/** Resolves opt-in `FlightRecorder` options from explicit config or env var. */
export function resolveFlightRecorderOptions(
  root: string,
  config: FlightRecorderConfig | undefined,
  env: Record<string, string | undefined> = process.env
): FlightRecorderOptions | null {
  const envRaw = env[FLIGHT_RECORDER_ENV]?.trim().toLowerCase();
  const envEnabled = envRaw === '1' || envRaw === 'true';
  const enabled = config?.enabled === true || (config?.enabled !== false && envEnabled);
  if (!enabled) return null;
  return {
    path: config?.path ?? join(root, FLIGHT_RECORDER_FILE),
    sessionId: '',
    provider: config?.provider ?? '',
    model: config?.model ?? null,
    cwd: config?.cwd ?? null,
    maxBytes: config?.maxBytes ?? FLIGHT_RECORDER_MAX_BYTES,
    gitDiffFallback: config?.gitDiffFallback ?? true,
    onError: config?.onError,
  };
}

/**
 * Local-only append-only JSONL observer for Switch Console sessions.
 *
 * Sibling of `ReasoningBuffer` and `ToolDetailBuffer`: consumes the normalized
 * `ProviderRuntimeEvent` stream before `ChatProjector` strips raw payloads.
 * Every record is scrubbed through `Redactions` (exact host tokens plus GitHub
 * token shapes) before touching disk, and write failures never crash the host.
 */
export class FlightRecorder {
  private readonly path: string;
  private readonly sessionId: string;
  private readonly provider: string;
  private readonly model: string | null;
  private readonly cwd: string | null;
  private readonly maxBytes: number;
  private readonly redactions: Redactions;
  private readonly gitDiffFallback: boolean;
  private readonly onError: (error: unknown) => void;

  private epoch: string | null = null;
  private headSha: string | null = null;
  private stepCounter = 0;
  private findingCounter = 0;
  private degraded = false;
  private errorReported = false;
  private queue: Promise<void> = Promise.resolve();

  private readonly inFlight = new Map<string, BufferedItem>();
  private readonly openRequests = new Map<string, OpenRequest>();
  private readonly openFindings = new Map<string, OpenFinding>();
  private readonly recentEditIds: string[] = [];
  private readonly turnHasEdit = new Set<string>();
  private readonly turnHasDiffCmd = new Set<string>();
  private readonly turnCompactions = new Map<string, Compaction[]>();

  constructor(options: FlightRecorderOptions) {
    this.path = options.path;
    this.sessionId = options.sessionId;
    this.provider = options.provider;
    this.model = options.model ?? null;
    this.cwd = options.cwd ?? null;
    this.maxBytes = options.maxBytes ?? FLIGHT_RECORDER_MAX_BYTES;
    this.redactions = options.redactions ?? new Redactions();
    this.gitDiffFallback = options.gitDiffFallback ?? true;
    this.onError =
      options.onError ??
      ((error) => {
        console.warn('FlightRecorder disabled after write error:', String(error));
      });
  }

  ingest(event: ProviderRuntimeEvent, epoch: string): void {
    if (this.degraded) return;
    if (this.epoch !== epoch) {
      this.resetEpoch(epoch, event.createdAt || new Date().toISOString());
    }

    switch (event.type) {
      case 'request.opened': {
        this.openRequests.set(event.requestId, {
          turnId: event.turnId,
          requestType: event.requestType,
          detail: event.detail ?? null,
        });
        return;
      }
      case 'request.resolved': {
        const req = this.openRequests.get(event.requestId);
        this.openRequests.delete(event.requestId);
        if (event.decision === 'decline' && req) {
          this.enqueue({
            ...this.envelope(event.createdAt),
            event_type: 'human_intervention',
            turn_id: req.turnId,
            kind: 'approval_decline',
            user_text: '',
            request_type: req.requestType,
            detail: req.detail,
            preceding_edit_ids: [...this.recentEditIds],
          });
        }
        return;
      }
      case 'item.started':
      case 'item.updated': {
        const item = this.upsertItem(event.turnId, event.item.id);
        if (event.item.payload) item.payload = event.item.payload;
        if (event.item.toolName) item.toolName = event.item.toolName;
        if (event.item.tool) item.tool = event.item.tool;
        if (event.item.title) item.title = event.item.title;
        if (event.item.text !== undefined && event.item.text.length > 0)
          item.text = event.item.text;
        return;
      }
      case 'item.delta':
      case 'content.delta': {
        const item = this.upsertItem(event.turnId, event.itemId);
        item.text += event.delta;
        return;
      }
      case 'item.completed': {
        const item = this.upsertItem(event.turnId, event.item.id);
        if (event.item.payload) item.payload = event.item.payload;
        if (event.item.toolName) item.toolName = event.item.toolName;
        if (event.item.tool) item.tool = event.item.tool;
        if (event.item.title) item.title = event.item.title;
        if (event.item.text !== undefined && event.item.text.length > 0)
          item.text = event.item.text;
        if (event.item.compaction) {
          const list = this.turnCompactions.get(event.turnId) ?? [];
          list.push(event.item.compaction);
          this.turnCompactions.set(event.turnId, list);
        }
        const completedKey = this.itemKey(event.turnId, event.item.id);
        this.inFlight.delete(completedKey);
        this.handleCompletedItem(event, item);
        return;
      }
      case 'turn.completed': {
        const compactions = this.turnCompactions.get(event.turnId) ?? [];
        const adHocReview =
          this.turnHasDiffCmd.has(event.turnId) && !this.turnHasEdit.has(event.turnId);
        this.turnCompactions.delete(event.turnId);
        this.turnHasDiffCmd.delete(event.turnId);
        this.turnHasEdit.delete(event.turnId);
        this.enqueue({
          ...this.envelope(event.createdAt),
          event_type: 'turn_summary',
          turn_id: event.turnId,
          outcome: event.outcome,
          error_kind: event.errorKind ?? null,
          usage: event.usage,
          compactions,
          ad_hoc_review_candidate: adHocReview,
        });
        return;
      }
      default:
        return;
    }
  }

  recordHumanIntervention(input: {
    turnId: string;
    kind: 'steer' | 'follow_up_after_edit';
    userText: string;
    ts?: string;
  }): void {
    if (this.degraded || this.epoch === null) return;
    if (input.kind === 'follow_up_after_edit' && this.recentEditIds.length === 0) return;
    this.enqueue({
      ...this.envelope(input.ts),
      event_type: 'human_intervention',
      turn_id: input.turnId,
      kind: input.kind,
      user_text: input.userText,
      request_type: null,
      detail: null,
      preceding_edit_ids: [...this.recentEditIds],
    });
  }

  async flush(): Promise<void> {
    await this.queue;
  }

  private envelope(ts?: string): EventEnvelope {
    return {
      schema_version: FLIGHT_RECORDER_SCHEMA_VERSION,
      ts: ts || new Date().toISOString(),
      session_id: this.sessionId,
      epoch: this.epoch ?? '',
    };
  }

  private itemKey(turnId: string, itemId: string): string {
    return JSON.stringify([turnId, itemId]);
  }

  private upsertItem(turnId: string, itemId: string): BufferedItem {
    const key = this.itemKey(turnId, itemId);
    const existing = this.inFlight.get(key);
    if (existing) return existing;
    const item: BufferedItem = {
      turnId,
      itemId,
      stepIndex: this.stepCounter++,
      startedAtMs: Date.now(),
      payload: null,
      text: '',
      toolName: null,
      tool: null,
      title: '',
      compactions: [],
    };
    this.inFlight.set(key, item);
    while (this.inFlight.size > ITEM_CACHE_LIMIT) {
      const oldest = this.inFlight.keys().next().value;
      if (oldest === undefined) break;
      this.inFlight.delete(oldest);
    }
    return item;
  }

  private resetEpoch(epoch: string, ts: string): void {
    this.epoch = epoch;
    this.headSha = null;
    this.stepCounter = 0;
    this.inFlight.clear();
    this.openRequests.clear();
    this.openFindings.clear();
    this.recentEditIds.length = 0;
    this.turnHasEdit.clear();
    this.turnHasDiffCmd.clear();
    this.turnCompactions.clear();

    this.enqueueTask(async () => {
      let branch: string | null = null;
      let baseSha: string | null = null;
      if (this.gitDiffFallback && this.cwd) {
        [branch, baseSha] = await Promise.all([
          this.gitCommand(['rev-parse', '--abbrev-ref', 'HEAD']),
          this.gitCommand(['rev-parse', 'HEAD']),
        ]);
        this.headSha = baseSha;
      }
      await this.writeLine({
        schema_version: FLIGHT_RECORDER_SCHEMA_VERSION,
        ts,
        session_id: this.sessionId,
        epoch,
        event_type: 'session_meta',
        provider: this.provider,
        model: this.model,
        repo_id: null,
        branch,
        base_sha: baseSha,
        cwd_hash: this.cwd ? sha256Short(this.cwd) : null,
      });
    });
  }

  private handleCompletedItem(
    event: Extract<ProviderRuntimeEvent, { type: 'item.completed' }>,
    item: BufferedItem
  ): void {
    const durationMs = Math.max(0, Date.now() - item.startedAtMs);
    const input = unwrapInput(item.payload);
    const ts = event.createdAt;

    if (event.item.type === 'file_change') {
      const rawPath =
        (typeof input?.file_path === 'string' && input.file_path) ||
        (typeof input?.Path === 'string' && input.Path) ||
        (typeof input?.TargetFile === 'string' && input.TargetFile) ||
        (typeof input?.AbsolutePath === 'string' && input.AbsolutePath) ||
        item.title;
      const filePath = normalizePath(rawPath, this.cwd);
      let rawDiff = '';
      let diffSource: DiffSource = 'path_only';
      if (typeof input?.old_string === 'string' && typeof input?.new_string === 'string') {
        rawDiff = makeInlineDiff(filePath, input.old_string, input.new_string);
        diffSource = 'edit_tool';
      } else if (typeof input?.content === 'string') {
        rawDiff = makeInlineDiff(filePath, '', input.content);
        diffSource = 'write_tool';
      } else if (item.text.includes('@@') || item.text.startsWith('--- ')) {
        rawDiff = item.text;
        diffSource = 'edit_tool';
      }
      this.enqueueEditSnapshot({
        ts,
        turnId: event.turnId,
        stepIndex: item.stepIndex,
        itemId: event.item.id,
        filePath,
        rawDiff,
        diffSource,
      });
      return;
    }

    if (event.item.type === 'command_execution') {
      const bashFiles = extractBashEditFiles(item.payload, event.raw?.payload);
      for (const bf of bashFiles) {
        const fp = normalizePath(bf.filePath ?? '', this.cwd);
        if (!fp) continue;
        this.enqueueEditSnapshot({
          ts,
          turnId: event.turnId,
          stepIndex: item.stepIndex,
          itemId: `${event.item.id}:${fp}`,
          filePath: fp,
          rawDiff: formatBashEditDiff(bf),
          diffSource: 'bash_edit_diff',
        });
      }

      const command =
        (typeof input?.command === 'string' && input.command) ||
        (typeof input?.CommandLine === 'string' && input.CommandLine) ||
        item.title;
      if (DIFF_REVIEW_CMD_RE.test(command)) this.turnHasDiffCmd.add(event.turnId);
      const commandKind = classifyCommand(command, bashFiles.length > 0);
      let exitCode: number | null =
        typeof item.payload?.exitCode === 'number' && Number.isFinite(item.payload.exitCode)
          ? item.payload.exitCode
          : null;
      if (exitCode === null) {
        const parsedExit = EXIT_CODE_RE.exec(item.text);
        if (parsedExit?.[1] !== undefined) exitCode = Number.parseInt(parsedExit[1], 10);
        else if (event.item.status === 'failed') exitCode = 1;
      }
      const isError = event.item.status === 'failed' || (exitCode !== null && exitCode !== 0);
      const clippedOut = clipHeadTail(
        item.text,
        FLIGHT_RECORDER_OUTPUT_HEAD,
        FLIGHT_RECORDER_OUTPUT_TAIL
      );
      this.enqueue({
        ...this.envelope(ts),
        event_type: 'verify_event',
        turn_id: event.turnId,
        step_index: item.stepIndex,
        item_id: event.item.id,
        command: command.slice(0, 500),
        command_kind: commandKind,
        exit_code: exitCode,
        is_error: isError,
        duration_ms: durationMs,
        output_head: clippedOut.head,
        output_tail: clippedOut.tail,
        truncated: clippedOut.truncated,
      });

      const inline = detectInlineScript(command);
      if (inline) {
        const clippedCode = clipUtf8(inline.code, FLIGHT_RECORDER_CODE_LIMIT);
        this.enqueue({
          ...this.envelope(ts),
          event_type: 'code_mode_event',
          turn_id: event.turnId,
          step_index: item.stepIndex,
          item_id: event.item.id,
          source: 'bash_inline_script',
          language: inline.language,
          code: clippedCode.text,
          guard_decision: 'shadow',
          ast_risk_flags: [],
          exit_code: exitCode,
          error_tail: isError ? item.text.slice(-500) : '',
          duration_ms: durationMs,
        });
      }
      return;
    }

    if (event.item.type === 'mcp_tool_call' || event.item.type === 'tool_call') {
      const { mcpServer, name } = splitMcpTool(item.tool, item.toolName);
      const isCodeMode = name.includes('code_mode_exec') || name.includes('guard_check');
      if (event.item.type === 'mcp_tool_call' || mcpServer !== null) {
        const argBytes = input ? Buffer.byteLength(JSON.stringify(input), 'utf8') : 0;
        const resultBytes = Buffer.byteLength(item.text, 'utf8');
        const isError = event.item.status === 'failed';
        this.enqueue({
          ...this.envelope(ts),
          event_type: 'mcp_tool_event',
          turn_id: event.turnId,
          step_index: item.stepIndex,
          item_id: event.item.id,
          mcp_server: mcpServer,
          tool_name: name,
          arg_bytes: argBytes,
          result_bytes: resultBytes,
          is_error: isError,
          duration_ms: durationMs,
          error_snippet: isError ? item.text.slice(0, 240) : null,
        });
      }
      if (isCodeMode) {
        const rawCode =
          typeof input?.code === 'string'
            ? input.code
            : isRecord(input?.Arguments) && typeof input.Arguments.code === 'string'
              ? input.Arguments.code
              : '';
        const clippedCode = clipUtf8(rawCode, FLIGHT_RECORDER_CODE_LIMIT);
        const cm = parseCodeModeOutput(item.text);
        this.enqueue({
          ...this.envelope(ts),
          event_type: 'code_mode_event',
          turn_id: event.turnId,
          step_index: item.stepIndex,
          item_id: event.item.id,
          source: 'code_mode_exec',
          language: typeof input?.language === 'string' ? input.language : 'python',
          code: clippedCode.text,
          guard_decision: cm.guardDecision,
          ast_risk_flags: cm.astRiskFlags,
          exit_code: cm.exitCode,
          error_tail: cm.errorTail,
          duration_ms: durationMs,
        });
      }
      return;
    }

    if (event.item.type === 'assistant_message') {
      const findings = parseSwitchReviewFindings(item.text);
      for (const f of findings) {
        const filePath = normalizePath(f.file_path, this.cwd);
        if (!filePath) continue;
        this.findingCounter += 1;
        const findingId = `rf_${sha256Short(`${event.turnId}:${this.findingCounter}:${filePath}:${f.invariant}`).slice(7, 15)}`;
        this.openFindings.set(findingId, {
          findingId,
          filePath,
          invariant: f.invariant,
          suggestedFix: f.suggested_fix,
        });
        this.enqueue({
          ...this.envelope(ts),
          event_type: 'review_finding',
          turn_id: event.turnId,
          step_index: item.stepIndex,
          finding_id: findingId,
          source: 'review_skill',
          git_head_sha: this.headSha,
          file_path: filePath,
          line_start: f.line_start,
          line_end: f.line_end,
          enclosing_symbol: null,
          file_role: null,
          severity: f.severity,
          category: f.category,
          invariant: f.invariant,
          suggested_fix: f.suggested_fix,
          hunk_hash: sha256Short(`${filePath}:${f.line_start}-${f.line_end}:${f.invariant}`),
        });
      }
    }
  }

  private enqueueEditSnapshot(input: {
    ts: string;
    turnId: string;
    stepIndex: number;
    itemId: string;
    filePath: string;
    rawDiff: string;
    diffSource: DiffSource;
  }): void {
    this.turnHasEdit.add(input.turnId);
    this.recentEditIds.push(input.itemId);
    while (this.recentEditIds.length > RECENT_EDIT_LIMIT) this.recentEditIds.shift();

    const matchedFindings: OpenFinding[] = [];
    for (const [id, finding] of this.openFindings) {
      if (finding.filePath === input.filePath) {
        matchedFindings.push(finding);
        this.openFindings.delete(id);
      }
    }

    this.enqueueTask(async () => {
      let diffText = input.rawDiff;
      let diffSource = input.diffSource;
      if (
        !diffText &&
        this.gitDiffFallback &&
        this.cwd &&
        input.filePath &&
        !input.filePath.startsWith('-')
      ) {
        const gitOut = await this.gitCommand(['diff', '--', input.filePath]);
        if (gitOut) {
          diffText = gitOut;
          diffSource = 'git_fallback';
        }
      }
      const clipped = clipDiff(diffText);
      await this.writeLine({
        ...this.envelope(input.ts),
        event_type: 'edit_snapshot',
        turn_id: input.turnId,
        step_index: input.stepIndex,
        item_id: input.itemId,
        file_path: input.filePath,
        before_sha256: sha256Short(`${input.filePath}:before:${input.stepIndex}`),
        after_sha256: sha256Short(clipped.diff || `${input.filePath}:after:${input.stepIndex}`),
        unified_diff: clipped.diff,
        diff_source: diffSource,
        truncated: clipped.truncated,
      });
      for (const finding of matchedFindings) {
        await this.writeLine({
          ...this.envelope(input.ts),
          event_type: 'finding_resolved',
          finding_id: finding.findingId,
          status: 'accepted',
          resolved_turn_id: input.turnId,
          resolved_commit_sha: this.headSha,
          fix_edit_ids: [input.itemId],
          bad_hunk: finding.invariant,
          good_hunk: clipped.diff.slice(0, 1200),
        });
      }
    });
  }

  private async gitCommand(args: string[]): Promise<string | null> {
    if (!this.cwd) return null;
    try {
      const { stdout } = await execFileAsync('git', args, {
        cwd: this.cwd,
        timeout: GIT_TIMEOUT_MS,
        maxBuffer: GIT_MAX_BUFFER,
      });
      const trimmed = stdout.trim();
      return trimmed.length > 0 ? trimmed : null;
    } catch {
      return null;
    }
  }

  private enqueue(event: FlightRecorderEvent): void {
    this.enqueueTask(() => this.writeLine(event));
  }

  private enqueueTask(task: () => Promise<void>): void {
    if (this.degraded) return;
    this.queue = this.queue.then(task).catch((error: unknown) => {
      this.degraded = true;
      if (!this.errorReported) {
        this.errorReported = true;
        this.onError(error);
      }
    });
  }

  private async writeLine(event: FlightRecorderEvent): Promise<void> {
    await mkdir(dirname(this.path), { recursive: true, mode: 0o700 });
    try {
      const info = await stat(this.path);
      if (info.size >= this.maxBytes) {
        await rename(this.path, `${this.path}.1`);
      }
    } catch (error: unknown) {
      if ((error as NodeJS.ErrnoException)?.code !== 'ENOENT') throw error;
    }
    const scrubbed = this.redactions.value(event);
    const file = await open(this.path, 'a', 0o600);
    try {
      await file.writeFile(`${JSON.stringify(scrubbed)}\n`);
    } finally {
      await file.close();
    }
  }
}
