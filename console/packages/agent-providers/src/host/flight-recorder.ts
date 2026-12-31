import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, open, readdir, readFile, realpath, rename, stat } from 'node:fs/promises';
import { basename, dirname, extname, isAbsolute, join, relative, resolve } from 'node:path';
import type { Origin } from '@switch-console/shared/session-v1';
import type { RuntimeMode } from '../adapter';
import type {
  Compaction,
  ItemStatus,
  ProviderRuntimeEvent,
  TokenUsage,
  TurnErrorKind,
  TurnOutcome,
} from '../events';
import {
  detectCommandTools,
  extractCommandPathArgs,
  parseCheckFailures,
  type ParsedCheckFailure,
} from './flight-recorder-parsers';
import { Redactions } from './redaction';

export const FLIGHT_RECORDER_SCHEMA_VERSION = 'flight-recorder-v1';
export const FLIGHT_RECORDER_ENV = 'SWITCH_FLIGHT_RECORDER';
export const FLIGHT_RECORDER_FILE = 'flight-recorder.jsonl';
export const FLIGHT_RECORDER_MAX_BYTES = 50 * 1024 * 1024;
export const FLIGHT_RECORDER_DIFF_LIMIT = 16 * 1024;
export const FLIGHT_RECORDER_CODE_LIMIT = 16 * 1024;
export const FLIGHT_RECORDER_OUTPUT_HEAD = 6 * 1024;
export const FLIGHT_RECORDER_OUTPUT_TAIL = 2 * 1024;
export const FOLLOW_UP_WINDOW_MS = 30 * 60 * 1000;

const GIT_TIMEOUT_MS = 1000;
const GIT_MAX_BUFFER = 256 * 1024;
const FILE_HASH_MAX_BYTES = 5 * 1024 * 1024;
const RECENT_EDIT_LIMIT = 20;
const RECENT_CHURN_FILE_LIMIT = 50;
const OPEN_CHECK_FAILURE_LIMIT = 200;
const RECENT_TOOL_ERROR_LIMIT = 200;
const ITEM_CACHE_LIMIT = 500;
const EVICTED_CACHE_LIMIT = 1000;
const MAX_CONTEXT_WALK_DEPTH = 12;
const MAX_CONTEXT_SKILLS = 100;

const INSTRUCTION_FILENAMES: readonly string[] = [
  'CLAUDE.md',
  'AGENTS.md',
  'GEMINI.md',
  '.cursorrules',
  '.github/copilot-instructions.md',
];

const LINT_CONFIG_FILENAMES: readonly string[] = [
  'pyproject.toml',
  'ruff.toml',
  '.ruff.toml',
  'mypy.ini',
  '.mypy.ini',
  'pyrightconfig.json',
  '.oxlintrc.json',
  '.oxfmtrc.json',
  'tsconfig.json',
  'eslint.config.js',
  'eslint.config.mjs',
  'eslint.config.ts',
  '.eslintrc.json',
  '.eslintrc.js',
  '.pre-commit-config.yaml',
  'clippy.toml',
  '.clippy.toml',
  'rustfmt.toml',
  '.golangci.yml',
];

const EXTENSION_LANGUAGES: Readonly<Record<string, string>> = {
  '.ts': 'typescript',
  '.mts': 'typescript',
  '.cts': 'typescript',
  '.tsx': 'tsx',
  '.js': 'javascript',
  '.mjs': 'javascript',
  '.cjs': 'javascript',
  '.jsx': 'jsx',
  '.py': 'python',
  '.pyi': 'python',
  '.rs': 'rust',
  '.go': 'go',
  '.java': 'java',
  '.kt': 'kotlin',
  '.kts': 'kotlin',
  '.c': 'c',
  '.h': 'c',
  '.cc': 'cpp',
  '.cpp': 'cpp',
  '.cxx': 'cpp',
  '.hpp': 'cpp',
  '.rb': 'ruby',
  '.sh': 'shell',
  '.bash': 'shell',
  '.zsh': 'shell',
  '.sql': 'sql',
  '.json': 'json',
  '.jsonc': 'json',
  '.yaml': 'yaml',
  '.yml': 'yaml',
  '.toml': 'toml',
  '.md': 'markdown',
  '.mdx': 'markdown',
  '.html': 'html',
  '.htm': 'html',
  '.css': 'css',
  '.scss': 'css',
  '.less': 'css',
  '.qnt': 'quint',
  '.tf': 'terraform',
  '.tfvars': 'terraform',
  '.nix': 'nix',
  '.swift': 'swift',
};

export type DiffSource =
  | 'edit_tool'
  | 'write_tool'
  | 'bash_edit_diff'
  | 'git_fallback'
  | 'path_only';

export type HumanInterventionKind = 'steer' | 'follow_up_after_edit' | 'approval_decline';

export type HumanInterventionCategory =
  | 'revert_request'
  | 'correction'
  | 'question'
  | 'new_requirement'
  | 'uncertain';

export type CommandKind = 'edit_script' | 'test' | 'lint' | 'build' | 'search' | 'shell';

export type ContextFileFingerprint = {
  path: string;
  sha256: string;
};

export type FlightRecorderConfig = {
  enabled?: boolean;
  path?: string;
  maxBytes?: number;
  cwd?: string;
  provider?: string;
  model?: string | null;
  runtimeMode?: RuntimeMode | null;
  skillsDir?: string | null;
  pluginDirs?: readonly string[];
  gitDiffFallback?: boolean;
  onError?: (error: unknown) => void;
  onWarning?: (message: string) => void;
};

export type FlightRecorderOptions = {
  path: string;
  sessionId: string;
  provider: string;
  model?: string | null;
  cwd?: string | null;
  runtimeMode?: RuntimeMode | null;
  skillsDir?: string | null;
  pluginDirs?: readonly string[];
  maxBytes?: number;
  redactions?: Redactions | null;
  gitDiffFallback?: boolean;
  onError?: (error: unknown) => void;
  onWarning?: (message: string) => void;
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
        runtime_mode: RuntimeMode | null;
        repo_id: string | null;
        branch: string | null;
        base_sha: string | null;
        cwd_hash: string | null;
      }
    | {
        event_type: 'context_fingerprint';
        instructions: ContextFileFingerprint[];
        skills: ContextFileFingerprint[];
        lint_configs: ContextFileFingerprint[];
        truncated: boolean;
      }
    | {
        event_type: 'edit_snapshot';
        turn_id: string;
        step_index: number;
        item_id: string;
        file_path: string;
        language: string | null;
        diff_sha256: string | null;
        file_sha256: string | null;
        unified_diff: string;
        diff_source: DiffSource;
        diff_cumulative: boolean;
        is_new_file: boolean | null;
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
        parsed_failures: ParsedCheckFailure[];
        parsed_failures_truncated: boolean;
      }
    | {
        event_type: 'human_intervention';
        turn_id: string;
        kind: HumanInterventionKind;
        category_heuristic: HumanInterventionCategory;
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
        status: 'candidate_resolved';
        resolved_turn_id: string;
        resolved_commit_sha: string | null;
        fix_edit_ids: string[];
        bad_hunk: string | null;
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
    | {
        event_type: 'tool_event';
        turn_id: string;
        step_index: number;
        item_id: string;
        item_type: 'tool_call' | 'file_change' | 'web_search' | 'subagent';
        tool_name: string;
        status: ItemStatus;
        target_path: string | null;
        language: string | null;
        arg_bytes: number;
        result_bytes: number;
        is_error: boolean;
        duration_ms: number | null;
        error_snippet: string | null;
      }
    | {
        event_type: 'failure_fix_pair';
        tool: string;
        rule_id: string | null;
        file_path: string;
        line: number | null;
        introduced_by_edit_id: string | null;
        failed_verify_id: string;
        failed_turn_id: string;
        fixed_by_edit_ids: string[];
        passed_verify_id: string;
        passed_turn_id: string;
      }
    | {
        event_type: 'edit_churn';
        turn_id: string;
        item_id: string;
        file_path: string;
        language: string | null;
        prior_edit_id: string;
        prior_turn_id: string;
        reverted_to_edit_id: string | null;
        same_turn: boolean;
        overlap_lines: number;
        is_revert: boolean;
      }
    | {
        event_type: 'repeated_tool_error';
        turn_id: string;
        item_id: string;
        source_event_type: 'verify_event' | 'tool_event' | 'mcp_tool_event';
        tool_name: string;
        target_path: string | null;
        signature_hash: string;
        repeat_count: number;
        item_ids: string[];
        error_snippet: string;
      }
    | {
        event_type: 'git_commit_event';
        turn_id: string;
        step_index: number;
        item_id: string;
        action: 'commit' | 'pr_create';
        commit_sha: string | null;
        branch: string | null;
        pr_url: string | null;
        pr_number: number | null;
      }
  );

type HunkRange = {
  oldStart: number;
  oldEnd: number;
  newStart: number;
  newEnd: number;
};

type RecentEditRecord = {
  itemId: string;
  turnId: string;
  fileSha256: string | null;
  hunks: HunkRange[];
  hadHumanSince: boolean;
};

type OpenCheckFailure = {
  key: string;
  tool: string;
  commandKind: CommandKind;
  ruleId: string | null;
  filePath: string;
  line: number | null;
  introducedByEditId: string | null;
  failedVerifyId: string;
  failedTurnId: string;
  candidateFixEditIds: string[];
};

type ToolErrorStreak = {
  signatureHash: string;
  count: number;
  itemIds: string[];
};

type PreEditSnapshot =
  | { status: 'exists'; text: string }
  | { status: 'missing' }
  | { status: 'unavailable' };

type BufferedItem = {
  turnId: string;
  itemId: string;
  stepIndex: number;
  startedAtMs: number | null;
  payload: Record<string, unknown> | null;
  text: string;
  toolName: string | null;
  tool: string | null;
  title: string;
  preEditRead: Promise<PreEditSnapshot> | null;
};

type OpenRequest = {
  turnId: string;
  requestType: string;
  detail: string | null;
};

type OpenFinding = {
  epoch: string;
  findingId: string;
  filePath: string;
  lineStart: number;
  lineEnd: number;
  invariant: string;
  suggestedFix: string;
};

type DiffHunk = {
  oldStart: number;
  oldEnd: number;
  newStart: number;
  newEnd: number;
  removedLines: string[];
  text: string;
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

const TEST_CMD_RE =
  /\b(?:pytest|vitest|cargo\s+test|bazel\s+test|pnpm\s+(?:--filter\s+\S+\s+)?test|playwright\s+test)\b/;
const LINT_CMD_RE = /\b(?:ruff|mypy|tsc|oxlint|eslint|clippy|ast-grep|cargo\s+check|pyright)\b/;
const BUILD_CMD_RE =
  /\b(?:pnpm\s+(?:--filter\s+\S+\s+)?(?:run\s+)?build|uv\s+(?:sync|build|lock)|cargo\s+build|bazel\s+build)\b/;
const SEARCH_CMD_RE =
  /\b(?:grep|rg|egrep|fgrep|find|sed|cat|head|tail|ls|wc|awk|git\s+(?:diff|log|show|status|grep))\b/;
const DIFF_REVIEW_CMD_RE = /\b(?:git\s+diff|gh\s+pr\s+diff)\b/;
const HUNK_HEADER_RE = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/;
const FAILED_EXIT_CODE_START_RE = /^Exit code:?\s+(\d+)(?:\r?\n|$)/;
const FAILED_EXIT_CODE_END_RE = /(?:^|\r?\n)Exit code:?\s+(\d+)$/;
const DIFF_CONTEXT_LINES = 3;
const DIFF_LCS_MAX_CELLS = 200_000;

export type FlightRecorderSecretRule = {
  rule: string;
  pattern: RegExp;
  replacement: string;
  scanPattern?: RegExp;
};

export const FLIGHT_RECORDER_SECRET_RULES: ReadonlyArray<FlightRecorderSecretRule> = [
  {
    rule: 'pem_private_key',
    pattern: /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'github_token',
    pattern: /\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{20,})\b/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'github_basic_auth_base64',
    pattern: /eC1hY2Nlc3MtdG9rZW46[A-Za-z0-9+/]{12,}={0,2}/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'aws_access_key_id',
    pattern: /\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'anthropic_api_key',
    pattern: /\bsk-ant-[A-Za-z0-9_-]{20,}\b/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'openai_api_key',
    pattern: /\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}\b/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'slack_token',
    pattern: /\bxox[baprs]-[A-Za-z0-9-]{10,}\b/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'slack_webhook_url',
    pattern: /https:\/\/hooks\.slack\.com\/services\/T[A-Z0-9]+\/B[A-Z0-9]+\/[A-Za-z0-9]+/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'google_api_key',
    pattern: /\bAIza[0-9A-Za-z_-]{35}\b/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'stripe_live_key',
    pattern: /\b(?:sk|rk)_live_[0-9A-Za-z]{16,}\b/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'npm_token',
    pattern: /\bnpm_[A-Za-z0-9]{20,}\b/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'pypi_token',
    pattern: /\bpypi-[A-Za-z0-9_-]{20,}\b/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'jwt',
    pattern: /\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g,
    replacement: '[REDACTED]',
  },
  {
    rule: 'bearer_header',
    pattern: /(\bAuthorization\s*:\s*Bearer\s+)(?!\[REDACTED\])[A-Za-z0-9._~+/=-]+/gi,
    replacement: '$1[REDACTED]',
    scanPattern: /\bAuthorization\s*:\s*Bearer\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{8,}/i,
  },
  {
    rule: 'dotenv_secret_assignment',
    pattern:
      /^(\s*(?:export\s+)?[A-Z0-9_]*(?:SECRET|TOKEN|API_KEY|APIKEY|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY|CREDENTIAL)[A-Z0-9_]*\s*=\s*)(?!\[REDACTED\])([^\r\n]+)$/gm,
    replacement: '$1[REDACTED]',
    scanPattern:
      /(?:^|\\n|")\s*(?:export\s+)?[A-Z0-9_]*(?:SECRET|TOKEN|API_KEY|APIKEY|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY|CREDENTIAL)[A-Z0-9_]*\s*=\s*(?!\[REDACTED\])[^\s"'\\,;]{4,}/m,
  },
];

function scrubFlightRecorderText(text: string): string {
  let out = text;
  for (const { pattern, replacement } of FLIGHT_RECORDER_SECRET_RULES) {
    out = out.replace(pattern, replacement);
  }
  return out;
}

/**
 * Applies broader secret-shape scrubbing for local flight-recorder payloads
 * (command output, user text, inline scripts, and full Write contents) on top
 * of host `Redactions`.
 */
export function scrubFlightRecorderSecrets<T>(input: T): T {
  const walk = (value: unknown): unknown => {
    if (typeof value === 'string') return scrubFlightRecorderText(value);
    if (Array.isArray(value)) return value.map(walk);
    if (value !== null && typeof value === 'object') {
      return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, walk(item)]));
    }
    return value;
  };
  return walk(input) as T;
}

const HEREDOC_INLINE_RE =
  /\b(python3?|node|ruby)\s+-\s*<<-?\s*['"]?([A-Za-z_][A-Za-z0-9_]*)['"]?\r?\n([\s\S]*?)\r?\n\2(?:\s|$)/;
const FLAG_INLINE_RE = /\b(python3?|node|ruby)\s+-(?:c|e)\s+(['"])([\s\S]*?)\2/;
const REVIEW_BLOCK_RE = /```switch-review-findings\s*\r?\n([\s\S]*?)```/g;
const NON_HUMAN_ACTOR_RE = /^(?:agent|system|bot):/i;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

const NEGATED_REVERT_RE =
  /\b(?:don'?t|do\s+not|never|no\s+need\s+to)\s+(?:revert|undo|roll\s*back|rollback|restore|back\s+out|scrap)\b/i;
const REVERT_REQUEST_RE =
  /\b(?:revert|undo|roll\s*back|rollback|restore\s+(?:the\s+)?(?:previous|old|original)|go\s+back\s+to|back\s+out\s+(?:that|this|the)|scrap\s+(?:that|this))\b/i;
const CORRECTION_RE =
  /\b(?:that's\s+(?:wrong|broken|incorrect)|this\s+is\s+(?:wrong|broken|incorrect)|it's\s+(?:still\s+)?(?:broken|wrong)|wrong\s+(?:file|line|approach|behavior|type|path|branch)|(?:it\s+)?doesn't\s+work|still\s+(?:failing|fails|broken)|not\s+what\s+i\s+(?:asked|meant|wanted)|don't\s+(?:do|use|change|touch|remove|delete|modify|add)|you\s+(?:forgot|missed|broke|removed))\b/i;
const POLITE_ADDITIVE_RE =
  /^\s*(?:can|could|would)\s+you\s+(?:also\s+|please\s+)?(?:add|implement|create|build|write|include|update|extend|support|open|start)\b/i;
const NEW_REQUIREMENT_RE =
  /^(?:also,?\s+(?:add|update|implement|create|include|write|support|handle|make)\b|now,?\s+(?:add|implement|create|update|let's|start|move\s+on)\b|next[,:]?\s+|please\s+(?:add|implement|create|build|write|include|support|open|start)\b|let's\s+(?:add|implement|create|build|write|open|start)\b|(?:can|could|would)\s+you\s+(?:also\s+|please\s+)?(?:add|implement|create|build|write|include|update|extend|support|open|start)\b)/i;

/**
 * Conservative, zero-latency heuristic label for a human steer or follow-up.
 * Defaults to `'uncertain'` rather than guessing on ambiguous messages.
 */
export function classifyHumanIntervention(text: string): HumanInterventionCategory {
  const normalized = text.trim().replaceAll('’', "'").replaceAll('‘', "'");
  if (!normalized) return 'uncertain';
  if (normalized.endsWith('?') && !POLITE_ADDITIVE_RE.test(normalized)) return 'question';
  if (NEGATED_REVERT_RE.test(normalized)) return 'uncertain';
  if (REVERT_REQUEST_RE.test(normalized)) return 'revert_request';
  if (CORRECTION_RE.test(normalized)) return 'correction';
  if (NEW_REQUIREMENT_RE.test(normalized)) return 'new_requirement';
  return 'uncertain';
}

const PUBLISH_ENV_ASSIGN_RE = /^[A-Za-z_][A-Za-z0-9_]*=.*$/;
const PR_URL_RE = /https:\/\/([^\s/]+)\/([^\s/]+\/[^\s/]+)\/pull\/(\d+)\b/;
const GIT_COMMIT_OUTPUT_RE =
  /^\[(detached HEAD|[^\s\]]+)(?:\s+\(root-commit\))?\s+([0-9a-f]{7,40})\]/m;

export type GitPublishActionMatch = {
  action: 'commit' | 'pr_create';
  gitCwd: string | null;
};

export type ParsedGitCommitOutput = {
  branch: string;
  commitSha: string;
};

export type ExtractedPullRequestUrl = {
  url: string;
  host: string;
  repoSlug: string;
  number: number;
};

type ShellSegment = {
  tokens: string[];
  followedByPipe: boolean;
};

function splitShellSegments(command: string): ShellSegment[] {
  const segments: ShellSegment[] = [];
  let tokens: string[] = [];
  let current = '';
  let hasToken = false;
  let quote: "'" | '"' | null = null;

  const flushToken = () => {
    if (hasToken) {
      tokens.push(current);
      current = '';
      hasToken = false;
    }
  };
  const flushSegment = (followedByPipe: boolean) => {
    flushToken();
    if (tokens.length > 0) {
      segments.push({ tokens, followedByPipe });
      tokens = [];
    }
  };

  for (let i = 0; i < command.length; i += 1) {
    const ch = command[i]!;
    if (quote === "'") {
      if (ch === "'") {
        quote = null;
      } else {
        current += ch;
        hasToken = true;
      }
      continue;
    }
    if (quote === '"') {
      if (ch === '\\' && i + 1 < command.length) {
        const next = command[i + 1]!;
        if (next === '"' || next === '\\' || next === '$' || next === '`') {
          current += next;
          hasToken = true;
          i += 1;
          continue;
        }
      }
      if (ch === '"') {
        quote = null;
      } else {
        current += ch;
        hasToken = true;
      }
      continue;
    }

    if (ch === '\\' && i + 1 < command.length) {
      current += command[i + 1]!;
      hasToken = true;
      i += 1;
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      hasToken = true;
      continue;
    }
    if (ch === ' ' || ch === '\t' || ch === '\r') {
      flushToken();
      continue;
    }
    if (ch === ';' || ch === '\n') {
      flushSegment(false);
      continue;
    }
    if (ch === '&') {
      if (command[i + 1] === '&') i += 1;
      flushSegment(false);
      continue;
    }
    if (ch === '|') {
      if (command[i + 1] === '|') {
        i += 1;
        flushSegment(false);
      } else {
        flushSegment(true);
      }
      continue;
    }
    current += ch;
    hasToken = true;
  }

  flushSegment(false);
  return segments;
}

/**
 * Detects `git commit` and `gh pr create` invocations in command order using
 * quote-aware shell segmentation, tracking `cd` and `git -C` working directories.
 */
export function detectGitPublishActions(command: string): GitPublishActionMatch[] {
  const matches: GitPublishActionMatch[] = [];
  const segments = splitShellSegments(command);
  let currentCd: string | null = null;
  let prevFollowedByPipe = false;

  for (const seg of segments) {
    const { tokens } = seg;
    let idx = 0;
    while (idx < tokens.length && PUBLISH_ENV_ASSIGN_RE.test(tokens[idx] ?? '')) idx += 1;
    const exe = (tokens[idx] ?? '').split('/').at(-1);

    if (exe === 'cd' && !prevFollowedByPipe && !seg.followedByPipe) {
      let argIdx = idx + 1;
      if (tokens[argIdx] === '--') argIdx += 1;
      const target = tokens[argIdx];
      if (target && target !== '-') {
        currentCd = isAbsolute(target) ? target : currentCd ? join(currentCd, target) : target;
      }
    } else if (exe === 'gh' && tokens[idx + 1] === 'pr' && tokens[idx + 2] === 'create') {
      matches.push({ action: 'pr_create', gitCwd: currentCd });
    } else if (exe === 'git') {
      let j = idx + 1;
      let effectiveDir: string | null = currentCd;
      while (j < tokens.length) {
        const flag = tokens[j] ?? '';
        if (!flag.startsWith('-')) break;
        if (flag === '-C') {
          const dirArg = tokens[j + 1];
          if (dirArg) {
            effectiveDir = isAbsolute(dirArg)
              ? dirArg
              : effectiveDir
                ? join(effectiveDir, dirArg)
                : dirArg;
          }
          j += 2;
        } else if (flag.startsWith('-C') && flag.length > 2) {
          const dirArg = flag.slice(2);
          effectiveDir = isAbsolute(dirArg)
            ? dirArg
            : effectiveDir
              ? join(effectiveDir, dirArg)
              : dirArg;
          j += 1;
        } else if (flag === '-c' || flag === '--git-dir' || flag === '--work-tree') {
          j += 2;
        } else {
          j += 1;
        }
      }
      if (tokens[j] === 'commit') {
        const commitArgs = tokens.slice(j + 1);
        if (!commitArgs.includes('--dry-run')) {
          matches.push({ action: 'commit', gitCwd: effectiveDir });
        }
      }
    }

    prevFollowedByPipe = seg.followedByPipe;
  }

  return matches;
}

/** Detects a `git commit` or `gh pr create` invocation from shell segment executable heads. */
export function detectGitPublishAction(command: string): 'commit' | 'pr_create' | null {
  const actions = detectGitPublishActions(command);
  return actions.find((a) => a.action === 'pr_create')?.action ?? actions[0]?.action ?? null;
}

/** Parses `[branch sha]` (including `(root-commit)` and `detached HEAD`) from `git commit` output. */
export function parseGitCommitOutput(text: string): ParsedGitCommitOutput | null {
  const match = GIT_COMMIT_OUTPUT_RE.exec(text);
  if (!match?.[1] || !match[2]) return null;
  return {
    branch: match[1] === 'detached HEAD' ? 'HEAD' : match[1],
    commitSha: match[2],
  };
}

/** Extracts a GitHub-style pull request URL, host, `owner/repo` slug, and number from command output. */
export function extractPullRequestUrl(text: string): ExtractedPullRequestUrl | null {
  const match = PR_URL_RE.exec(text);
  if (!match?.[1] || !match[2] || !match[3]) return null;
  const num = Number.parseInt(match[3], 10);
  if (!Number.isFinite(num) || num <= 0) return null;
  return { url: match[0], host: match[1], repoSlug: match[2], number: num };
}

/** True when a command's origin represents a human sender rather than an agent or system. */
export function isHumanOrigin(origin: Origin): boolean {
  const actor = origin.actorId.trim();
  if (!actor) return false;
  if (actor === 'system' || actor === 'switch') return false;
  if (NON_HUMAN_ACTOR_RE.test(actor)) return false;
  if (origin.surface === 'system' || origin.surface === 'agent') return false;
  return true;
}

function sha256Hex(data: string | Buffer): string {
  return `sha256:${createHash('sha256').update(data).digest('hex')}`;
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

/** Strips only the known `cwd` prefix so repo-relative directories such as `src/ws/` survive. */
function normalizePath(filePath: string, cwd: string | null): string {
  if (!filePath) return '';
  const norm = filePath.replaceAll('\\', '/');
  if (cwd) {
    const cwdNorm = cwd.replaceAll('\\', '/').replace(/\/+$/, '');
    if (norm.startsWith(`${cwdNorm}/`)) return norm.slice(cwdNorm.length + 1);
  }
  return norm.replace(/^\.\//, '');
}

function classifyCommand(
  command: string,
  hasEditDiff: boolean,
  commandTools: ReadonlySet<string>
): CommandKind {
  if (hasEditDiff) return 'edit_script';
  if (commandTools.has('pytest') || commandTools.has('vitest') || commandTools.has('cargo-test')) {
    return 'test';
  }
  if (
    commandTools.has('ruff') ||
    commandTools.has('ruff-format') ||
    commandTools.has('mypy') ||
    commandTools.has('pyright') ||
    commandTools.has('tsc') ||
    commandTools.has('oxlint') ||
    commandTools.has('eslint') ||
    commandTools.has('clippy')
  ) {
    return 'lint';
  }
  if (commandTools.has('cargo')) return 'build';
  if (SEARCH_CMD_RE.test(command)) return 'search';
  if (TEST_CMD_RE.test(command)) return 'test';
  if (LINT_CMD_RE.test(command)) return 'lint';
  if (BUILD_CMD_RE.test(command)) return 'build';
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

function extractFilePath(input: Record<string, unknown> | null, fallbackTitle: string): string {
  return (
    (typeof input?.file_path === 'string' && input.file_path) ||
    (typeof input?.Path === 'string' && input.Path) ||
    (typeof input?.TargetFile === 'string' && input.TargetFile) ||
    (typeof input?.AbsolutePath === 'string' && input.AbsolutePath) ||
    fallbackTitle
  );
}

function extractTargetPath(
  input: Record<string, unknown> | null,
  cwd: string | null
): string | null {
  const raw =
    (typeof input?.file_path === 'string' && input.file_path) ||
    (typeof input?.path === 'string' && input.path) ||
    (typeof input?.Path === 'string' && input.Path) ||
    (typeof input?.TargetFile === 'string' && input.TargetFile) ||
    (typeof input?.AbsolutePath === 'string' && input.AbsolutePath) ||
    '';
  if (!raw) return null;
  const normalized = normalizePath(raw, cwd);
  return normalized || null;
}

function extractToolUseResult(rawPayload: unknown): Record<string, unknown> | null {
  if (!isRecord(rawPayload)) return null;
  return isRecord(rawPayload.tool_use_result) ? rawPayload.tool_use_result : null;
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

function extractCommandExitCode(
  payload: Record<string, unknown> | null,
  rawPayload: unknown,
  status: ItemStatus,
  text: string
): number | null {
  if (isFiniteNumber(payload?.exitCode)) return payload.exitCode;
  if (isFiniteNumber(payload?.exit_code)) return payload.exit_code;
  if (isRecord(rawPayload)) {
    if (isFiniteNumber(rawPayload.exitCode)) return rawPayload.exitCode;
    if (isFiniteNumber(rawPayload.exit_code)) return rawPayload.exit_code;
    const tur = extractToolUseResult(rawPayload);
    if (isFiniteNumber(tur?.exitCode)) return tur.exitCode;
    if (isFiniteNumber(tur?.exit_code)) return tur.exit_code;
  }
  if (status === 'failed' && text) {
    const trimmed = text.trim();
    const match = FAILED_EXIT_CODE_START_RE.exec(trimmed) ?? FAILED_EXIT_CODE_END_RE.exec(trimmed);
    if (match?.[1] !== undefined) {
      const parsed = Number.parseInt(match[1], 10);
      if (Number.isFinite(parsed)) return parsed;
    }
  }
  return null;
}

function extractBashEditFiles(
  payload: Record<string, unknown> | null,
  rawPayload: unknown
): BashEditFile[] {
  const direct = payload?.bashEditDiff;
  if (isRecord(direct) && Array.isArray(direct.files)) return direct.files as BashEditFile[];
  const tur = extractToolUseResult(rawPayload);
  if (isRecord(tur?.bashEditDiff) && Array.isArray(tur.bashEditDiff.files)) {
    return tur.bashEditDiff.files as BashEditFile[];
  }
  return [];
}

function splitDiffLines(text: string): string[] {
  if (!text) return [];
  const normalized = text.replace(/\r?\n$/, '');
  if (!normalized) return [];
  return normalized.split(/\r?\n/);
}

function formatStructuredPatch(filePath: string, hunks: unknown): string {
  if (!Array.isArray(hunks) || hunks.length === 0) return '';
  const bodyLines: string[] = [];
  for (const hunk of hunks) {
    if (!isRecord(hunk) || !Array.isArray(hunk.lines)) continue;
    const oldStart = isFiniteNumber(hunk.oldStart) ? hunk.oldStart : 0;
    const oldLines = isFiniteNumber(hunk.oldLines) ? hunk.oldLines : 0;
    const newStart = isFiniteNumber(hunk.newStart) ? hunk.newStart : 0;
    const newLines = isFiniteNumber(hunk.newLines) ? hunk.newLines : 0;
    bodyLines.push(`@@ -${oldStart},${oldLines} +${newStart},${newLines} @@`);
    for (const line of hunk.lines) bodyLines.push(String(line));
  }
  if (bodyLines.length === 0) return '';
  return [`--- a/${filePath}`, `+++ b/${filePath}`, ...bodyLines].join('\n');
}

function locateUniqueLine(fileText: string, needle: string): number | null {
  if (!needle) return null;
  const normFile = fileText.replaceAll('\r\n', '\n');
  const normNeedle = needle.replaceAll('\r\n', '\n');
  const first = normFile.indexOf(normNeedle);
  if (first === -1) return null;
  if (normFile.indexOf(normNeedle, first + 1) !== -1) return null;
  let line = 1;
  for (let i = 0; i < first; i += 1) {
    if (normFile.charCodeAt(i) === 10) line += 1;
  }
  return line;
}

function makeInlineDiff(
  filePath: string,
  oldText: string,
  newText: string,
  startLine: number | null
): string {
  const lines = [`--- a/${filePath}`, `+++ b/${filePath}`];
  const oldLines = splitDiffLines(oldText);
  const newLines = splitDiffLines(newText);
  if (startLine !== null) {
    const oldStart = oldLines.length === 0 ? Math.max(0, startLine - 1) : startLine;
    const newStart = newLines.length === 0 ? Math.max(0, startLine - 1) : startLine;
    lines.push(`@@ -${oldStart},${oldLines.length} +${newStart},${newLines.length} @@`);
  }
  for (const line of oldLines) lines.push(`-${line}`);
  for (const line of newLines) lines.push(`+${line}`);
  return lines.join('\n');
}

function makeCreateDiff(filePath: string, content: string): string {
  const lines = ['--- /dev/null', `+++ b/${filePath}`];
  const contentLines = splitDiffLines(content);
  if (contentLines.length > 0) {
    lines.push(`@@ -0,0 +1,${contentLines.length} @@`);
    for (const line of contentLines) lines.push(`+${line}`);
  }
  return lines.join('\n');
}

type DiffOp = { kind: 'equal' | 'del' | 'add'; line: string; oldLine: number; newLine: number };

function computeUnifiedDiff(filePath: string, beforeText: string, afterText: string): string {
  const beforeLines = splitDiffLines(beforeText);
  const afterLines = splitDiffLines(afterText);

  let prefix = 0;
  const maxPrefix = Math.min(beforeLines.length, afterLines.length);
  while (prefix < maxPrefix && beforeLines[prefix] === afterLines[prefix]) {
    prefix += 1;
  }

  let beforeEnd = beforeLines.length;
  let afterEnd = afterLines.length;
  while (
    beforeEnd > prefix &&
    afterEnd > prefix &&
    beforeLines[beforeEnd - 1] === afterLines[afterEnd - 1]
  ) {
    beforeEnd -= 1;
    afterEnd -= 1;
  }

  if (beforeEnd === prefix && afterEnd === prefix) return '';

  const midBefore = beforeLines.slice(prefix, beforeEnd);
  const midAfter = afterLines.slice(prefix, afterEnd);
  const ops: DiffOp[] = [];

  for (let i = 0; i < prefix; i += 1) {
    ops.push({ kind: 'equal', line: beforeLines[i] ?? '', oldLine: i + 1, newLine: i + 1 });
  }

  if (midBefore.length * midAfter.length <= DIFF_LCS_MAX_CELLS) {
    const m = midBefore.length;
    const n = midAfter.length;
    const dp = new Int32Array((m + 1) * (n + 1));
    for (let i = m - 1; i >= 0; i -= 1) {
      const rowOffset = i * (n + 1);
      const nextRowOffset = (i + 1) * (n + 1);
      for (let j = n - 1; j >= 0; j -= 1) {
        if (midBefore[i] === midAfter[j]) {
          dp[rowOffset + j] = (dp[nextRowOffset + j + 1] ?? 0) + 1;
        } else {
          const down = dp[nextRowOffset + j] ?? 0;
          const right = dp[rowOffset + j + 1] ?? 0;
          dp[rowOffset + j] = down >= right ? down : right;
        }
      }
    }
    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (midBefore[i] === midAfter[j]) {
        ops.push({
          kind: 'equal',
          line: midBefore[i] ?? '',
          oldLine: prefix + i + 1,
          newLine: prefix + j + 1,
        });
        i += 1;
        j += 1;
      } else if ((dp[(i + 1) * (n + 1) + j] ?? 0) >= (dp[i * (n + 1) + j + 1] ?? 0)) {
        ops.push({
          kind: 'del',
          line: midBefore[i] ?? '',
          oldLine: prefix + i + 1,
          newLine: prefix + j + 1,
        });
        i += 1;
      } else {
        ops.push({
          kind: 'add',
          line: midAfter[j] ?? '',
          oldLine: prefix + i + 1,
          newLine: prefix + j + 1,
        });
        j += 1;
      }
    }
    while (i < m) {
      ops.push({
        kind: 'del',
        line: midBefore[i] ?? '',
        oldLine: prefix + i + 1,
        newLine: prefix + j + 1,
      });
      i += 1;
    }
    while (j < n) {
      ops.push({
        kind: 'add',
        line: midAfter[j] ?? '',
        oldLine: prefix + i + 1,
        newLine: prefix + j + 1,
      });
      j += 1;
    }
  } else {
    for (let i = 0; i < midBefore.length; i += 1) {
      ops.push({
        kind: 'del',
        line: midBefore[i] ?? '',
        oldLine: prefix + i + 1,
        newLine: prefix + 1,
      });
    }
    for (let j = 0; j < midAfter.length; j += 1) {
      ops.push({
        kind: 'add',
        line: midAfter[j] ?? '',
        oldLine: beforeEnd + 1,
        newLine: prefix + j + 1,
      });
    }
  }

  for (let k = 0; k < beforeLines.length - beforeEnd; k += 1) {
    ops.push({
      kind: 'equal',
      line: beforeLines[beforeEnd + k] ?? '',
      oldLine: beforeEnd + k + 1,
      newLine: afterEnd + k + 1,
    });
  }

  const changeIndexes: number[] = [];
  for (let idx = 0; idx < ops.length; idx += 1) {
    if (ops[idx]?.kind !== 'equal') changeIndexes.push(idx);
  }
  if (changeIndexes.length === 0) return '';

  const ranges: Array<[number, number]> = [];
  let rangeStart = Math.max(0, (changeIndexes[0] ?? 0) - DIFF_CONTEXT_LINES);
  let rangeEnd = Math.min(ops.length - 1, (changeIndexes[0] ?? 0) + DIFF_CONTEXT_LINES);
  for (let idx = 1; idx < changeIndexes.length; idx += 1) {
    const change = changeIndexes[idx] ?? 0;
    const nextStart = Math.max(0, change - DIFF_CONTEXT_LINES);
    const nextEnd = Math.min(ops.length - 1, change + DIFF_CONTEXT_LINES);
    if (nextStart <= rangeEnd + 1) {
      rangeEnd = nextEnd;
    } else {
      ranges.push([rangeStart, rangeEnd]);
      rangeStart = nextStart;
      rangeEnd = nextEnd;
    }
  }
  ranges.push([rangeStart, rangeEnd]);

  const out = [`--- a/${filePath}`, `+++ b/${filePath}`];
  for (const [start, end] of ranges) {
    const slice = ops.slice(start, end + 1);
    let oldCount = 0;
    let newCount = 0;
    const body: string[] = [];
    for (const op of slice) {
      if (op.kind === 'equal') {
        oldCount += 1;
        newCount += 1;
        body.push(` ${op.line}`);
      } else if (op.kind === 'del') {
        oldCount += 1;
        body.push(`-${op.line}`);
      } else {
        newCount += 1;
        body.push(`+${op.line}`);
      }
    }
    const firstOp = slice[0]!;
    const oldStart = oldCount === 0 ? Math.max(0, firstOp.oldLine - 1) : firstOp.oldLine;
    const newStart = newCount === 0 ? Math.max(0, firstOp.newLine - 1) : firstOp.newLine;
    out.push(`@@ -${oldStart},${oldCount} +${newStart},${newCount} @@`);
    out.push(...body);
  }
  return out.join('\n');
}

function extractDiffHunks(diff: string): DiffHunk[] {
  const hunks: DiffHunk[] = [];
  let current: {
    oldStart: number;
    oldEnd: number;
    newStart: number;
    newEnd: number;
    removedLines: string[];
    lines: string[];
  } | null = null;

  const flush = () => {
    if (!current) return;
    hunks.push({
      oldStart: current.oldStart,
      oldEnd: current.oldEnd,
      newStart: current.newStart,
      newEnd: current.newEnd,
      removedLines: current.removedLines,
      text: current.lines.join('\n'),
    });
    current = null;
  };

  for (const line of diff.split(/\r?\n/)) {
    const match = HUNK_HEADER_RE.exec(line);
    if (match?.[1] !== undefined && match[3] !== undefined) {
      flush();
      const oldStart = Number.parseInt(match[1], 10);
      const oldLines = match[2] !== undefined ? Number.parseInt(match[2], 10) : 1;
      const newStart = Number.parseInt(match[3], 10);
      const newLines = match[4] !== undefined ? Number.parseInt(match[4], 10) : 1;
      current = {
        oldStart,
        oldEnd: oldLines === 0 ? oldStart : oldStart + oldLines - 1,
        newStart,
        newEnd: newLines === 0 ? newStart : newStart + newLines - 1,
        removedLines: [],
        lines: [line],
      };
      continue;
    }
    if (!current) continue;
    if (line.startsWith('diff --git ') || line.startsWith('--- ') || line.startsWith('+++ ')) {
      flush();
      continue;
    }
    current.lines.push(line);
    if (line.startsWith('-')) current.removedLines.push(line.slice(1));
  }
  flush();
  return hunks;
}

const SIGNATURE_ANSI_RE = /\u001b\[[0-9;]*[A-Za-z]/g;
const SIGNATURE_TIMESTAMP_RE = /\b\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b/g;
const SIGNATURE_DURATION_RE = /\b\d+(?:\.\d+)?(?:ms|s|m|h)\b/g;
const SIGNATURE_HEX_RE = /\b0x[0-9a-f]{4,}\b/gi;

function normalizeErrorForSignature(text: string): string {
  return text
    .replace(SIGNATURE_ANSI_RE, '')
    .replace(SIGNATURE_TIMESTAMP_RE, '<ts>')
    .replace(SIGNATURE_DURATION_RE, '<dur>')
    .replace(SIGNATURE_HEX_RE, '<hex>')
    .replace(/\s+/g, ' ')
    .trim();
}

function checkFailureKey(failure: {
  tool: string;
  rule_id: string | null;
  file_path: string | null;
  message: string;
}): string {
  if (failure.rule_id) {
    return `${failure.tool}\0${failure.rule_id}\0${failure.file_path ?? ''}`;
  }
  return `${failure.tool}\0\0${failure.file_path ?? ''}\0${sha256Short(normalizeErrorForSignature(failure.message))}`;
}

function rangeOverlapLines(aStart: number, aEnd: number, bStart: number, bEnd: number): number {
  const start = Math.max(aStart, bStart);
  const end = Math.min(aEnd, bEnd);
  return start <= end ? end - start + 1 : 0;
}

function rangesOverlap(aStart: number, aEnd: number, bStart: number, bEnd: number): boolean {
  return aStart <= bEnd && bStart <= aEnd;
}

function detectInlineScript(command: string): { language: string; code: string } | null {
  const heredoc = HEREDOC_INLINE_RE.exec(command);
  if (heredoc?.[1] && heredoc[3] !== undefined) {
    return {
      language: heredoc[1].startsWith('python') ? 'python' : heredoc[1],
      code: heredoc[3],
    };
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
 * pure-Markdown `code-review` skill (`.claude/skills/code-review/SKILL.md`).
 * Malformed blocks are disclosed through `onMalformed` rather than silently
 * dropped or throwing into the host stream.
 */
export function parseSwitchReviewFindings(
  text: string,
  onMalformed?: (reason: string) => void
): ReviewFindingDraft[] {
  const results: ReviewFindingDraft[] = [];
  REVIEW_BLOCK_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = REVIEW_BLOCK_RE.exec(text)) !== null) {
    const rawJson = match[1]?.trim();
    if (!rawJson) {
      onMalformed?.('empty switch-review-findings block');
      continue;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(rawJson);
    } catch {
      onMalformed?.('invalid JSON in switch-review-findings block');
      continue;
    }
    if (!Array.isArray(parsed)) {
      onMalformed?.('switch-review-findings block is not a JSON array');
      continue;
    }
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
        severity:
          typeof entry.severity === 'string' && entry.severity.trim()
            ? entry.severity.trim()
            : 'unknown',
        category:
          typeof entry.category === 'string' && entry.category.trim()
            ? entry.category.trim()
            : 'unknown',
        invariant,
        suggested_fix: typeof entry.suggested_fix === 'string' ? entry.suggested_fix : '',
      });
    }
  }
  return results;
}

const SCP_REMOTE_RE = /^(?:[^@/\s]+@)?([A-Za-z0-9.-]+):(.+)$/;
const WINDOWS_DRIVE_RE = /^[A-Za-z]:[\\/]/;

/**
 * Normalizes a git remote URL into a canonical `host/path` key so HTTPS and
 * SSH remotes for the same repository produce the same cross-machine `repo_id`.
 * Local filesystem paths return `null`.
 */
export function normalizeGitRemoteUrl(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (!trimmed) return null;
  if (
    trimmed.startsWith('/') ||
    trimmed.startsWith('./') ||
    trimmed.startsWith('../') ||
    trimmed.startsWith('file://') ||
    WINDOWS_DRIVE_RE.test(trimmed)
  ) {
    return null;
  }

  let host = '';
  let pathPart = '';
  if (trimmed.includes('://')) {
    let parsed: URL;
    try {
      parsed = new URL(trimmed);
    } catch {
      return null;
    }
    const protocol = parsed.protocol.toLowerCase();
    if (
      protocol !== 'https:' &&
      protocol !== 'http:' &&
      protocol !== 'ssh:' &&
      protocol !== 'git:'
    ) {
      return null;
    }
    const hostname = parsed.hostname.toLowerCase();
    if (!hostname) return null;
    const port = parsed.port;
    const defaultPort =
      (protocol === 'https:' && port === '443') ||
      (protocol === 'http:' && port === '80') ||
      (protocol === 'ssh:' && port === '22') ||
      (protocol === 'git:' && port === '9418');
    host = port && !defaultPort ? `${hostname}:${port}` : hostname;
    pathPart = parsed.pathname;
  } else {
    const scp = SCP_REMOTE_RE.exec(trimmed);
    if (!scp?.[1] || !scp[2]) return null;
    host = scp[1].toLowerCase();
    pathPart = scp[2];
  }

  const normalizedPath = pathPart
    .replace(/^\/+/, '')
    .replace(/\/+$/, '')
    .replace(/\.git$/i, '')
    .toLowerCase();
  if (!normalizedPath) return null;
  return `${host}/${normalizedPath}`;
}

/** Detects a coarse programming/config language label from a file path. */
export function detectFileLanguage(filePath: string | null): string | null {
  if (!filePath) return null;
  const base = basename(filePath.replaceAll('\\', '/'));
  if (!base) return null;
  if (base === 'Dockerfile' || base.startsWith('Dockerfile.')) return 'dockerfile';
  if (base === 'Makefile' || base === 'GNUmakefile') return 'makefile';
  if (base === 'Justfile' || base === 'justfile') return 'just';
  const ext = extname(base).toLowerCase();
  return EXTENSION_LANGUAGES[ext] ?? null;
}

const VERSION_DIR_RE = /^(?:v?\d+(?:\.\d+)+(?:[-+].+)?|[0-9a-f]{7,40})$/i;

function compareByPath(a: ContextFileFingerprint, b: ContextFileFingerprint): number {
  if (a.path < b.path) return -1;
  if (a.path > b.path) return 1;
  return 0;
}

async function resolvePluginLabel(pluginDir: string): Promise<string> {
  for (const manifestPath of [
    join(pluginDir, '.claude-plugin', 'plugin.json'),
    join(pluginDir, 'plugin.json'),
  ]) {
    try {
      const parsed: unknown = JSON.parse(await readFile(manifestPath, 'utf8'));
      if (isRecord(parsed) && typeof parsed.name === 'string' && parsed.name.trim()) {
        return parsed.name.trim();
      }
    } catch {
      // Missing or unreadable manifest falls through to folder heuristic.
    }
  }
  const base = basename(pluginDir);
  const parent = basename(dirname(pluginDir));
  if (VERSION_DIR_RE.test(base) && parent && parent !== '.' && parent !== '/') {
    return `${parent}@${base}`;
  }
  return base;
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
    runtimeMode: config?.runtimeMode ?? null,
    skillsDir: config?.skillsDir ?? null,
    pluginDirs: config?.pluginDirs ? [...config.pluginDirs] : [],
    maxBytes: config?.maxBytes ?? FLIGHT_RECORDER_MAX_BYTES,
    gitDiffFallback: config?.gitDiffFallback ?? true,
    onError: config?.onError,
    onWarning: config?.onWarning,
  };
}

/**
 * Local-only append-only JSONL observer for Switch Console sessions.
 *
 * Sibling of `ReasoningBuffer` and `ToolDetailBuffer`: consumes the normalized
 * `ProviderRuntimeEvent` stream before `ChatProjector` strips raw payloads.
 *
 * Unlike `ToolDetailBuffer` and `ReasoningBuffer` — whose raw tool payloads
 * are never journaled because `session-v1` journals are synced to Switch and
 * surfaced in Slack — `FlightRecorder` is an explicit opt-in, local-only
 * (`0o600`) exception written strictly to the host's own session directory.
 * Every record runs through `Redactions` plus `scrubFlightRecorderSecrets`
 * before touching disk, and write failures never crash the host. Any future
 * cross-machine collection must run a gitleaks-class secret scanner first.
 */
export class FlightRecorder {
  private readonly path: string;
  private readonly sessionId: string;
  private readonly provider: string;
  private readonly model: string | null;
  private readonly cwd: string | null;
  private readonly runtimeMode: RuntimeMode | null;
  private readonly skillsDir: string | null;
  private readonly pluginDirs: readonly string[];
  private readonly maxBytes: number;
  private readonly redactions: Redactions;
  private readonly gitDiffFallback: boolean;
  private readonly onError: (error: unknown) => void;
  private readonly onWarning: (message: string) => void;

  private epoch: string | null = null;
  private stepCounter = 0;
  private findingCounter = 0;
  private degraded = false;
  private errorReported = false;
  private dirReady = false;
  private lastEditAtMs: number | null = null;
  private queue: Promise<void> = Promise.resolve();

  private readonly warned = new Set<string>();
  private readonly inFlight = new Map<string, BufferedItem>();
  private readonly evictedItems = new Set<string>();
  private readonly openRequests = new Map<string, OpenRequest>();
  private readonly openFindings = new Map<string, OpenFinding>();
  private readonly recentFileEdits = new Map<string, RecentEditRecord[]>();
  private readonly openCheckFailures = new Map<string, OpenCheckFailure>();
  private readonly recentToolErrors = new Map<string, ToolErrorStreak>();
  private readonly editsSinceLastUserMessage: string[] = [];
  private readonly turnHasEdit = new Set<string>();
  private readonly turnHasDiffCmd = new Set<string>();
  private readonly turnCompactions = new Map<string, Compaction[]>();

  constructor(options: FlightRecorderOptions) {
    this.path = options.path;
    this.sessionId = options.sessionId;
    this.provider = options.provider;
    this.model = options.model ?? null;
    this.cwd = options.cwd ?? null;
    this.runtimeMode = options.runtimeMode ?? null;
    this.skillsDir = options.skillsDir ?? null;
    this.pluginDirs = options.pluginDirs ? [...options.pluginDirs] : [];
    this.maxBytes = options.maxBytes ?? FLIGHT_RECORDER_MAX_BYTES;
    this.redactions = options.redactions ?? new Redactions();
    this.gitDiffFallback = options.gitDiffFallback ?? true;
    this.onError =
      options.onError ??
      ((error) => {
        console.warn('FlightRecorder disabled after write error:', String(error));
      });
    this.onWarning =
      options.onWarning ??
      ((message) => {
        console.warn(`FlightRecorder: ${message}`);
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
            category_heuristic: 'uncertain',
            user_text: '',
            request_type: req.requestType,
            detail: req.detail,
            preceding_edit_ids: [...this.editsSinceLastUserMessage],
          });
        }
        return;
      }
      case 'item.started':
      case 'item.updated': {
        const item = this.upsertItem(event.turnId, event.item.id, true);
        if (event.item.payload) item.payload = event.item.payload;
        if (event.item.toolName) item.toolName = event.item.toolName;
        if (event.item.tool) item.tool = event.item.tool;
        if (event.item.title) item.title = event.item.title;
        if (event.item.text !== undefined && event.item.text.length > 0)
          item.text = event.item.text;
        if (event.item.type === 'file_change' && item.preEditRead === null && this.cwd) {
          const input = unwrapInput(item.payload);
          const filePath = normalizePath(extractFilePath(input, item.title), this.cwd);
          if (filePath && !filePath.startsWith('-')) {
            item.preEditRead = this.readPreEditFile(filePath);
          }
        }
        return;
      }
      case 'item.delta':
      case 'content.delta': {
        const item = this.upsertItem(event.turnId, event.itemId, true);
        item.text += event.delta;
        return;
      }
      case 'item.completed': {
        const completedKey = this.itemKey(event.turnId, event.item.id);
        if (this.evictedItems.delete(completedKey)) return;
        const item = this.upsertItem(event.turnId, event.item.id, false);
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
    origin: Origin;
    ts?: string;
  }): void {
    if (this.degraded || this.epoch === null) return;
    if (!isHumanOrigin(input.origin)) return;
    const capturedEpoch = this.epoch;
    const preceding = [...this.editsSinceLastUserMessage];
    const lastEditMs = this.lastEditAtMs;
    this.editsSinceLastUserMessage.length = 0;
    this.lastEditAtMs = null;
    const envelope = this.envelope(input.ts);
    const shouldWrite = (() => {
      if (input.kind !== 'follow_up_after_edit') return true;
      const parsedTs = input.ts ? Date.parse(input.ts) : Number.NaN;
      const nowMs = Number.isFinite(parsedTs) ? parsedTs : Date.now();
      return (
        preceding.length > 0 && lastEditMs !== null && nowMs - lastEditMs <= FOLLOW_UP_WINDOW_MS
      );
    })();
    this.enqueueTask(async () => {
      if (this.epoch === capturedEpoch) {
        for (const edits of this.recentFileEdits.values()) {
          for (const edit of edits) edit.hadHumanSince = true;
        }
      }
      if (!shouldWrite) return;
      await this.writeLine({
        ...envelope,
        event_type: 'human_intervention',
        turn_id: input.turnId,
        kind: input.kind,
        category_heuristic: classifyHumanIntervention(input.userText),
        user_text: input.userText,
        request_type: null,
        detail: null,
        preceding_edit_ids: preceding,
      });
    });
  }

  async flush(): Promise<void> {
    await this.queue;
  }

  private warnOnce(key: string, message: string): void {
    if (this.warned.has(key)) return;
    this.warned.add(key);
    this.onWarning(message);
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

  private upsertItem(turnId: string, itemId: string, sawStartSignal: boolean): BufferedItem {
    const key = this.itemKey(turnId, itemId);
    const existing = this.inFlight.get(key);
    if (existing) return existing;
    const item: BufferedItem = {
      turnId,
      itemId,
      stepIndex: this.stepCounter++,
      startedAtMs: sawStartSignal ? Date.now() : null,
      payload: null,
      text: '',
      toolName: null,
      tool: null,
      title: '',
      preEditRead: null,
    };
    this.inFlight.set(key, item);
    while (this.inFlight.size > ITEM_CACHE_LIMIT) {
      const oldest = this.inFlight.keys().next().value;
      if (oldest === undefined) break;
      this.inFlight.delete(oldest);
      this.evictedItems.add(oldest);
      while (this.evictedItems.size > EVICTED_CACHE_LIMIT) {
        const drop = this.evictedItems.values().next().value;
        if (drop === undefined) break;
        this.evictedItems.delete(drop);
      }
      this.warnOnce(
        'in_flight_eviction',
        `in-flight item buffer exceeded ${ITEM_CACHE_LIMIT}; evicted item completions will be skipped rather than fabricated`
      );
    }
    return item;
  }

  private resetEpoch(epoch: string, ts: string): void {
    this.epoch = epoch;
    this.stepCounter = 0;
    this.inFlight.clear();
    this.evictedItems.clear();
    this.openRequests.clear();
    this.openFindings.clear();
    this.recentFileEdits.clear();
    this.openCheckFailures.clear();
    this.recentToolErrors.clear();
    this.editsSinceLastUserMessage.length = 0;
    this.lastEditAtMs = null;
    this.turnHasEdit.clear();
    this.turnHasDiffCmd.clear();
    this.turnCompactions.clear();

    const envelope: EventEnvelope = {
      schema_version: FLIGHT_RECORDER_SCHEMA_VERSION,
      ts,
      session_id: this.sessionId,
      epoch,
    };
    this.enqueueTask(async () => {
      let branch: string | null = null;
      let baseSha: string | null = null;
      let remoteOrigin: string | null = null;
      let repoRoot: string | null = null;
      if (this.cwd) {
        [remoteOrigin, repoRoot] = await Promise.all([
          this.readGitRemoteOrigin(),
          this.readGitRepoRoot(),
        ]);
        if (this.gitDiffFallback) {
          [branch, baseSha] = await Promise.all([
            this.gitCommand(['rev-parse', '--abbrev-ref', 'HEAD']),
            this.gitCommand(['rev-parse', 'HEAD']),
          ]);
        }
      }
      const normalizedRemote = remoteOrigin ? normalizeGitRemoteUrl(remoteOrigin) : null;
      await this.writeLine({
        ...envelope,
        event_type: 'session_meta',
        provider: this.provider,
        model: this.model,
        runtime_mode: this.runtimeMode,
        repo_id: normalizedRemote ? sha256Short(normalizedRemote) : null,
        branch,
        base_sha: baseSha,
        cwd_hash: this.cwd ? sha256Short(this.cwd) : null,
      });
      const fingerprint = await this.collectContextFingerprint(repoRoot);
      await this.writeLine({
        ...envelope,
        event_type: 'context_fingerprint',
        ...fingerprint,
      });
    });
  }

  private handleCompletedItem(
    event: Extract<ProviderRuntimeEvent, { type: 'item.completed' }>,
    item: BufferedItem
  ): void {
    const durationMs =
      item.startedAtMs === null ? null : Math.max(0, Date.now() - item.startedAtMs);
    const input = unwrapInput(item.payload);
    const ts = event.createdAt;

    if (event.item.type === 'file_change') {
      const rawPath = extractFilePath(input, item.title);
      const filePath = normalizePath(rawPath, this.cwd);
      if (event.item.status !== 'completed') {
        const serializedArgs = input ? JSON.stringify(input) : '';
        const argBytes = serializedArgs ? Buffer.byteLength(serializedArgs, 'utf8') : 0;
        const resultBytes = Buffer.byteLength(item.text, 'utf8');
        const isError = event.item.status === 'failed';
        const toolName = item.tool ?? item.toolName ?? 'file_change';
        const targetPath = filePath || null;
        const errorSnippet = isError ? item.text.slice(0, 240) : null;
        const envelope = this.envelope(ts);
        const capturedEpoch = envelope.epoch;
        const callKey = `tool:file_change:${toolName}:${targetPath ?? ''}:${sha256Short(serializedArgs)}`;
        this.enqueueTask(async () => {
          await this.writeLine({
            ...envelope,
            event_type: 'tool_event',
            turn_id: event.turnId,
            step_index: item.stepIndex,
            item_id: event.item.id,
            item_type: 'file_change',
            tool_name: toolName,
            status: event.item.status,
            target_path: targetPath,
            language: detectFileLanguage(targetPath),
            arg_bytes: argBytes,
            result_bytes: resultBytes,
            is_error: isError,
            duration_ms: durationMs,
            error_snippet: errorSnippet,
          });
          await this.trackToolErrorOutcome({
            envelope,
            capturedEpoch,
            turnId: event.turnId,
            itemId: event.item.id,
            sourceEventType: 'tool_event',
            toolName,
            targetPath,
            callKey,
            isError,
            errorSnippet: errorSnippet ?? '',
            errorSignatureInput: normalizeErrorForSignature(errorSnippet ?? ''),
          });
        });
        return;
      }

      const tur = extractToolUseResult(event.raw?.payload);
      const turType = typeof tur?.type === 'string' ? tur.type : null;
      const structuredPatch = formatStructuredPatch(filePath, tur?.structuredPatch);
      const oldString = typeof input?.old_string === 'string' ? input.old_string : null;
      const newString = typeof input?.new_string === 'string' ? input.new_string : null;
      const writeContent = typeof input?.content === 'string' ? input.content : null;
      const isEdit = oldString !== null && newString !== null;
      const isWrite = writeContent !== null;
      const postEditRead =
        isEdit && !structuredPatch && this.cwd && filePath && !filePath.startsWith('-')
          ? this.readUtf8FileIfSmall(filePath)
          : null;

      this.enqueueEditSnapshot({
        ts,
        turnId: event.turnId,
        stepIndex: item.stepIndex,
        itemId: event.item.id,
        filePath,
        rawDiff:
          structuredPatch ||
          (!isEdit && !isWrite && (item.text.includes('@@') || item.text.startsWith('--- '))
            ? item.text
            : ''),
        diffSource: isWrite ? 'write_tool' : isEdit ? 'edit_tool' : 'path_only',
        diffCumulative: false,
        isNewFile: null,
        structuredPatch,
        turType,
        editStrings: isEdit ? { oldString, newString } : null,
        writeContent,
        itemTextDiff:
          !structuredPatch &&
          !isEdit &&
          !isWrite &&
          (item.text.includes('@@') || item.text.startsWith('--- '))
            ? item.text
            : null,
        preEditRead: item.preEditRead,
        postEditRead,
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
          diffCumulative: false,
          isNewFile: null,
          structuredPatch: '',
          turType: null,
          editStrings: null,
          writeContent: null,
          itemTextDiff: null,
          preEditRead: null,
          postEditRead: null,
        });
      }

      const command =
        (typeof input?.command === 'string' && input.command) ||
        (typeof input?.CommandLine === 'string' && input.CommandLine) ||
        item.title;
      if (DIFF_REVIEW_CMD_RE.test(command)) this.turnHasDiffCmd.add(event.turnId);
      const commandTools = detectCommandTools(command);
      const commandKind = classifyCommand(command, bashFiles.length > 0, commandTools);
      const exitCode = extractCommandExitCode(
        item.payload,
        event.raw?.payload,
        event.item.status,
        item.text
      );
      const isError = event.item.status === 'failed' || (exitCode !== null && exitCode !== 0);
      const clippedOut = clipHeadTail(
        item.text,
        FLIGHT_RECORDER_OUTPUT_HEAD,
        FLIGHT_RECORDER_OUTPUT_TAIL
      );
      const isCheckKind =
        commandKind === 'lint' || commandKind === 'test' || commandKind === 'build';
      const parsed =
        isError && isCheckKind
          ? parseCheckFailures(command, item.text, (p) => normalizePath(p, this.cwd))
          : { failures: [], truncated: false };
      const scopePaths = isCheckKind
        ? extractCommandPathArgs(command, (p) => normalizePath(p, this.cwd))
        : null;
      const verifyEnvelope = this.envelope(ts);
      const capturedEpoch = verifyEnvelope.epoch;
      const verifyKey = `verify:${command.trim()}`;
      const errorSnippet = isError ? (clippedOut.tail || clippedOut.head).slice(0, 240) : '';
      const errorSignatureInput =
        parsed.failures.length > 0
          ? parsed.failures.map(checkFailureKey).sort().join('\n')
          : normalizeErrorForSignature(`${clippedOut.head}\n${clippedOut.tail}`);
      this.enqueueTask(async () => {
        await this.writeLine({
          ...verifyEnvelope,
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
          parsed_failures: parsed.failures,
          parsed_failures_truncated: parsed.truncated,
        });

        if (this.epoch !== capturedEpoch) return;

        const canCloseFailures =
          isCheckKind && (!isError || (parsed.failures.length > 0 && !parsed.truncated));
        if (canCloseFailures) {
          const currentKeys = new Set(parsed.failures.map(checkFailureKey));
          for (const [key, open] of this.openCheckFailures) {
            if (open.candidateFixEditIds.length === 0) continue;
            if (currentKeys.has(key)) continue;
            if (!commandTools.has(open.tool)) continue;
            if (scopePaths !== null) {
              const inScope = scopePaths.some(
                (scope) => open.filePath === scope || open.filePath.startsWith(`${scope}/`)
              );
              if (!inScope) continue;
            }
            this.openCheckFailures.delete(key);
            await this.writeLine({
              ...verifyEnvelope,
              event_type: 'failure_fix_pair',
              tool: open.tool,
              rule_id: open.ruleId,
              file_path: open.filePath,
              line: open.line,
              introduced_by_edit_id: open.introducedByEditId,
              failed_verify_id: open.failedVerifyId,
              failed_turn_id: open.failedTurnId,
              fixed_by_edit_ids: [...open.candidateFixEditIds],
              passed_verify_id: event.item.id,
              passed_turn_id: event.turnId,
            });
          }
        }

        if (isError) {
          for (const failure of parsed.failures) {
            if (!failure.file_path) continue;
            const key = checkFailureKey(failure);
            const introducedByEditId = this.findIntroducingEditId(failure.file_path, failure.line);
            const existing = this.openCheckFailures.get(key);
            if (existing) {
              existing.line = failure.line;
              existing.failedVerifyId = event.item.id;
              existing.failedTurnId = event.turnId;
              if (introducedByEditId !== null && existing.introducedByEditId === null) {
                existing.introducedByEditId = introducedByEditId;
              }
              continue;
            }
            this.openCheckFailures.set(key, {
              key,
              tool: failure.tool,
              commandKind,
              ruleId: failure.rule_id,
              filePath: failure.file_path,
              line: failure.line,
              introducedByEditId,
              failedVerifyId: event.item.id,
              failedTurnId: event.turnId,
              candidateFixEditIds: [],
            });
            while (this.openCheckFailures.size > OPEN_CHECK_FAILURE_LIMIT) {
              const oldest = this.openCheckFailures.keys().next().value;
              if (oldest === undefined) break;
              this.openCheckFailures.delete(oldest);
            }
          }
        }

        await this.trackToolErrorOutcome({
          envelope: verifyEnvelope,
          capturedEpoch,
          turnId: event.turnId,
          itemId: event.item.id,
          sourceEventType: 'verify_event',
          toolName: commandTools.values().next().value ?? commandKind,
          targetPath: null,
          callKey: verifyKey,
          isError,
          errorSnippet,
          errorSignatureInput,
        });
      });

      if (!isError) {
        const gitActions = detectGitPublishActions(command);
        if (gitActions.length > 0) {
          const parsedCommit = parseGitCommitOutput(item.text);
          const prInfo = gitActions.some((a) => a.action === 'pr_create')
            ? extractPullRequestUrl(item.text)
            : null;
          const lookups = gitActions.map((match) => {
            const targetCwd = match.gitCwd
              ? isAbsolute(match.gitCwd)
                ? match.gitCwd
                : this.cwd
                  ? resolve(this.cwd, match.gitCwd)
                  : match.gitCwd
              : this.cwd;
            const headPromise = targetCwd
              ? Promise.all([
                  this.gitCommandIn(targetCwd, ['rev-parse', 'HEAD'], [128]),
                  this.gitCommandIn(targetCwd, ['rev-parse', '--abbrev-ref', 'HEAD'], [128]),
                ])
              : Promise.resolve<[string | null, string | null]>([null, null]);
            return { match, headPromise };
          });
          this.enqueueTask(async () => {
            for (const { match, headPromise } of lookups) {
              const [headSha, headBranch] = await headPromise;
              let commitSha: string | null = headSha;
              let branch: string | null = headBranch;
              if (match.action === 'commit' && parsedCommit) {
                if (headSha && headSha.startsWith(parsedCommit.commitSha)) {
                  commitSha = headSha;
                  branch = headBranch ?? parsedCommit.branch;
                } else {
                  commitSha = parsedCommit.commitSha;
                  branch = parsedCommit.branch;
                }
              }
              await this.writeLine({
                ...verifyEnvelope,
                event_type: 'git_commit_event',
                turn_id: event.turnId,
                step_index: item.stepIndex,
                item_id: event.item.id,
                action: match.action,
                commit_sha: commitSha,
                branch,
                pr_url: match.action === 'pr_create' ? (prInfo?.url ?? null) : null,
                pr_number: match.action === 'pr_create' ? (prInfo?.number ?? null) : null,
              });
            }
          });
        }
      }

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
      const serializedArgs = input ? JSON.stringify(input) : '';
      const argBytes = serializedArgs ? Buffer.byteLength(serializedArgs, 'utf8') : 0;
      const resultBytes = Buffer.byteLength(item.text, 'utf8');
      const isError = event.item.status === 'failed';
      const errorSnippet = isError ? item.text.slice(0, 240) : null;
      const toolEnvelope = this.envelope(ts);
      const capturedEpoch = toolEnvelope.epoch;
      if (event.item.type === 'mcp_tool_call' || mcpServer !== null) {
        const callKey = `mcp:${mcpServer ?? ''}:${name}:${sha256Short(serializedArgs)}`;
        this.enqueueTask(async () => {
          await this.writeLine({
            ...toolEnvelope,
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
            error_snippet: errorSnippet,
          });
          await this.trackToolErrorOutcome({
            envelope: toolEnvelope,
            capturedEpoch,
            turnId: event.turnId,
            itemId: event.item.id,
            sourceEventType: 'mcp_tool_event',
            toolName: mcpServer ? `${mcpServer}:${name}` : name,
            targetPath: null,
            callKey,
            isError,
            errorSnippet: errorSnippet ?? '',
            errorSignatureInput: normalizeErrorForSignature(errorSnippet ?? ''),
          });
        });
      } else {
        const targetPath = extractTargetPath(input, this.cwd);
        const callKey = `tool:tool_call:${name}:${targetPath ?? ''}:${sha256Short(serializedArgs)}`;
        this.enqueueTask(async () => {
          await this.writeLine({
            ...toolEnvelope,
            event_type: 'tool_event',
            turn_id: event.turnId,
            step_index: item.stepIndex,
            item_id: event.item.id,
            item_type: 'tool_call',
            tool_name: name,
            status: event.item.status,
            target_path: targetPath,
            language: detectFileLanguage(targetPath),
            arg_bytes: argBytes,
            result_bytes: resultBytes,
            is_error: isError,
            duration_ms: durationMs,
            error_snippet: errorSnippet,
          });
          await this.trackToolErrorOutcome({
            envelope: toolEnvelope,
            capturedEpoch,
            turnId: event.turnId,
            itemId: event.item.id,
            sourceEventType: 'tool_event',
            toolName: name,
            targetPath,
            callKey,
            isError,
            errorSnippet: errorSnippet ?? '',
            errorSignatureInput: normalizeErrorForSignature(errorSnippet ?? ''),
          });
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

    if (event.item.type === 'web_search' || event.item.type === 'subagent') {
      const serializedArgs = input ? JSON.stringify(input) : '';
      const argBytes = serializedArgs ? Buffer.byteLength(serializedArgs, 'utf8') : 0;
      const resultBytes = Buffer.byteLength(item.text, 'utf8');
      const isError = event.item.status === 'failed';
      const errorSnippet = isError ? item.text.slice(0, 240) : null;
      const targetPath = extractTargetPath(input, this.cwd);
      const toolName = item.tool ?? item.toolName ?? event.item.type;
      const itemType = event.item.type;
      const toolEnvelope = this.envelope(ts);
      const capturedEpoch = toolEnvelope.epoch;
      const callKey = `tool:${itemType}:${toolName}:${targetPath ?? ''}:${sha256Short(serializedArgs)}`;
      this.enqueueTask(async () => {
        await this.writeLine({
          ...toolEnvelope,
          event_type: 'tool_event',
          turn_id: event.turnId,
          step_index: item.stepIndex,
          item_id: event.item.id,
          item_type: itemType,
          tool_name: toolName,
          status: event.item.status,
          target_path: targetPath,
          language: detectFileLanguage(targetPath),
          arg_bytes: argBytes,
          result_bytes: resultBytes,
          is_error: isError,
          duration_ms: durationMs,
          error_snippet: errorSnippet,
        });
        await this.trackToolErrorOutcome({
          envelope: toolEnvelope,
          capturedEpoch,
          turnId: event.turnId,
          itemId: event.item.id,
          sourceEventType: 'tool_event',
          toolName,
          targetPath,
          callKey,
          isError,
          errorSnippet: errorSnippet ?? '',
          errorSignatureInput: normalizeErrorForSignature(errorSnippet ?? ''),
        });
      });
      return;
    }

    if (event.item.type === 'assistant_message') {
      const findings = parseSwitchReviewFindings(item.text, (reason) =>
        this.warnOnce(`malformed_review:${reason}`, reason)
      );
      if (findings.length === 0) return;
      const envelope = this.envelope(ts);
      const findingEpoch = envelope.epoch;
      const pendingFindings: Array<{
        findingId: string;
        filePath: string;
        draft: ReviewFindingDraft;
      }> = [];
      for (const f of findings) {
        const filePath = normalizePath(f.file_path, this.cwd);
        if (!filePath) continue;
        this.findingCounter += 1;
        const findingId = `rf_${sha256Short(`${event.turnId}:${this.findingCounter}:${filePath}:${f.invariant}`).slice(7, 15)}`;
        this.openFindings.set(findingId, {
          epoch: findingEpoch,
          findingId,
          filePath,
          lineStart: f.line_start,
          lineEnd: f.line_end,
          invariant: f.invariant,
          suggestedFix: f.suggested_fix,
        });
        pendingFindings.push({ findingId, filePath, draft: f });
      }
      if (pendingFindings.length === 0) return;
      this.enqueueTask(async () => {
        const headSha =
          this.gitDiffFallback && this.cwd ? await this.gitCommand(['rev-parse', 'HEAD']) : null;
        for (const entry of pendingFindings) {
          const f = entry.draft;
          await this.writeLine({
            ...envelope,
            event_type: 'review_finding',
            turn_id: event.turnId,
            step_index: item.stepIndex,
            finding_id: entry.findingId,
            source: 'review_skill',
            git_head_sha: headSha,
            file_path: entry.filePath,
            line_start: f.line_start,
            line_end: f.line_end,
            enclosing_symbol: null,
            file_role: null,
            severity: f.severity,
            category: f.category,
            invariant: f.invariant,
            suggested_fix: f.suggested_fix,
            hunk_hash: sha256Short(
              `${entry.filePath}:${f.line_start}-${f.line_end}:${f.invariant}`
            ),
          });
        }
      });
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
    diffCumulative: boolean;
    isNewFile: boolean | null;
    structuredPatch: string;
    turType: string | null;
    editStrings: { oldString: string; newString: string } | null;
    writeContent: string | null;
    itemTextDiff: string | null;
    preEditRead: Promise<PreEditSnapshot> | null;
    postEditRead: Promise<string | null> | null;
  }): void {
    const envelope = this.envelope(input.ts);
    const capturedEpoch = envelope.epoch;
    this.turnHasEdit.add(input.turnId);
    this.editsSinceLastUserMessage.push(input.itemId);
    while (this.editsSinceLastUserMessage.length > RECENT_EDIT_LIMIT) {
      this.editsSinceLastUserMessage.shift();
    }
    const parsedTs = input.ts ? Date.parse(input.ts) : Number.NaN;
    this.lastEditAtMs = Number.isFinite(parsedTs) ? parsedTs : Date.now();

    this.enqueueTask(async () => {
      let diffText = input.rawDiff;
      let diffSource = input.diffSource;
      let diffCumulative = input.diffCumulative;
      let isNewFile = input.isNewFile;
      const canUseGit =
        this.gitDiffFallback &&
        Boolean(this.cwd) &&
        Boolean(input.filePath) &&
        !input.filePath.startsWith('-');

      if (input.structuredPatch) {
        diffText = input.structuredPatch;
        diffSource = input.writeContent !== null ? 'write_tool' : 'edit_tool';
        diffCumulative = false;
        isNewFile = input.turType === 'create' ? true : false;
      } else if (input.editStrings) {
        const postEditText = input.postEditRead ? await input.postEditRead : null;
        const startLine =
          postEditText !== null
            ? locateUniqueLine(postEditText, input.editStrings.newString)
            : null;
        diffText = makeInlineDiff(
          input.filePath,
          input.editStrings.oldString,
          input.editStrings.newString,
          startLine
        );
        diffSource = 'edit_tool';
        diffCumulative = false;
        isNewFile = false;
        if (extractDiffHunks(diffText).length === 0 && canUseGit) {
          const gitOut = await this.gitCommand(['diff', '--', input.filePath]);
          if (gitOut && extractDiffHunks(gitOut).length > 0) {
            diffText = gitOut;
            diffSource = 'git_fallback';
            diffCumulative = true;
          }
        }
      } else if (input.writeContent !== null) {
        if (input.turType === 'create') {
          diffText = makeCreateDiff(input.filePath, input.writeContent);
          diffSource = 'write_tool';
          diffCumulative = false;
          isNewFile = true;
        } else {
          const preEdit = input.preEditRead ? await input.preEditRead : null;
          if (preEdit?.status === 'missing') {
            diffText = makeCreateDiff(input.filePath, input.writeContent);
            diffSource = 'write_tool';
            diffCumulative = false;
            isNewFile = true;
          } else if (preEdit?.status === 'exists' && preEdit.text !== input.writeContent) {
            diffText = computeUnifiedDiff(input.filePath, preEdit.text, input.writeContent);
            diffSource = 'write_tool';
            diffCumulative = false;
            isNewFile = false;
          } else if (canUseGit) {
            const headFile = await this.readGitHeadFile(input.filePath);
            if (headFile?.found) {
              isNewFile = false;
              diffText = computeUnifiedDiff(input.filePath, headFile.text, input.writeContent);
              if (diffText) {
                diffSource = 'git_fallback';
                diffCumulative = true;
              } else {
                diffSource = 'write_tool';
                diffCumulative = false;
              }
            } else if (headFile && !headFile.found) {
              diffText = makeCreateDiff(input.filePath, input.writeContent);
              diffSource = 'write_tool';
              diffCumulative = false;
              isNewFile = preEdit?.status === 'exists' ? false : true;
            } else {
              diffText = makeCreateDiff(input.filePath, input.writeContent);
              diffSource = 'write_tool';
              diffCumulative = false;
              isNewFile = null;
            }
          } else {
            diffText = makeCreateDiff(input.filePath, input.writeContent);
            diffSource = 'write_tool';
            diffCumulative = false;
            isNewFile = null;
          }
        }
      } else if (input.itemTextDiff !== null) {
        diffText = input.itemTextDiff;
        diffSource = 'edit_tool';
        diffCumulative = false;
        isNewFile = null;
      } else if (!diffText && canUseGit) {
        const gitOut = await this.gitCommand(['diff', '--', input.filePath]);
        if (gitOut) {
          diffText = gitOut;
          diffSource = 'git_fallback';
          diffCumulative = true;
          isNewFile = false;
        }
      }

      const clipped = clipDiff(diffText);
      const fileSha = await this.readFileSha256(input.filePath);
      await this.writeLine({
        ...envelope,
        event_type: 'edit_snapshot',
        turn_id: input.turnId,
        step_index: input.stepIndex,
        item_id: input.itemId,
        file_path: input.filePath,
        language: detectFileLanguage(input.filePath),
        diff_sha256: clipped.diff ? sha256Hex(clipped.diff) : null,
        file_sha256: fileSha,
        unified_diff: clipped.diff,
        diff_source: diffSource,
        diff_cumulative: diffCumulative,
        is_new_file: isNewFile,
        truncated: clipped.truncated,
      });

      if (diffCumulative || this.epoch !== capturedEpoch) return;
      const hunks = extractDiffHunks(diffText);
      const hunkRanges: HunkRange[] = hunks.map((h) => ({
        oldStart: h.oldStart,
        oldEnd: h.oldEnd,
        newStart: h.newStart,
        newEnd: h.newEnd,
      }));
      const language = detectFileLanguage(input.filePath);

      const priorEdits = this.recentFileEdits.get(input.filePath) ?? [];
      const latestEdit = priorEdits.at(-1);
      let revertMatch: RecentEditRecord | undefined;
      if (
        fileSha !== null &&
        latestEdit &&
        !latestEdit.hadHumanSince &&
        latestEdit.fileSha256 !== fileSha
      ) {
        for (let i = priorEdits.length - 1; i >= 0; i -= 1) {
          const prior = priorEdits[i]!;
          if (prior.hadHumanSince) break;
          if (prior.fileSha256 === fileSha) {
            revertMatch = prior;
            break;
          }
        }
      }

      let overlapPrior: RecentEditRecord | null = null;
      let overlapLines = 0;
      if (hunkRanges.length > 0) {
        for (let i = priorEdits.length - 1; i >= 0; i -= 1) {
          const prior = priorEdits[i]!;
          if (prior.hadHumanSince) break;
          let totalOverlap = 0;
          for (const curr of hunkRanges) {
            for (const prev of prior.hunks) {
              totalOverlap += rangeOverlapLines(
                curr.oldStart,
                curr.oldEnd,
                prev.newStart,
                prev.newEnd
              );
            }
          }
          if (totalOverlap > 0) {
            overlapPrior = prior;
            overlapLines = totalOverlap;
            break;
          }
        }
      }

      if (revertMatch || (overlapPrior && overlapLines > 0)) {
        const churnPrior = (revertMatch ? latestEdit : overlapPrior) ?? overlapPrior!;
        await this.writeLine({
          ...envelope,
          event_type: 'edit_churn',
          turn_id: input.turnId,
          item_id: input.itemId,
          file_path: input.filePath,
          language,
          prior_edit_id: churnPrior.itemId,
          prior_turn_id: churnPrior.turnId,
          reverted_to_edit_id: revertMatch?.itemId ?? null,
          same_turn: churnPrior.turnId === input.turnId,
          overlap_lines: overlapLines,
          is_revert: Boolean(revertMatch),
        });
      }

      priorEdits.push({
        itemId: input.itemId,
        turnId: input.turnId,
        fileSha256: fileSha,
        hunks: hunkRanges,
        hadHumanSince: false,
      });
      while (priorEdits.length > RECENT_EDIT_LIMIT) priorEdits.shift();
      this.recentFileEdits.delete(input.filePath);
      this.recentFileEdits.set(input.filePath, priorEdits);
      while (this.recentFileEdits.size > RECENT_CHURN_FILE_LIMIT) {
        const oldestFile = this.recentFileEdits.keys().next().value;
        if (oldestFile === undefined) break;
        this.recentFileEdits.delete(oldestFile);
      }

      for (const failure of this.openCheckFailures.values()) {
        if (failure.filePath !== input.filePath) continue;
        const touchesFailure =
          failure.line === null ||
          hunkRanges.some(
            (h) =>
              rangesOverlap(failure.line!, failure.line!, h.oldStart, h.oldEnd) ||
              rangesOverlap(failure.line!, failure.line!, h.newStart, h.newEnd)
          );
        if (touchesFailure && !failure.candidateFixEditIds.includes(input.itemId)) {
          failure.candidateFixEditIds.push(input.itemId);
        }
      }

      const matched: Array<{ finding: OpenFinding; badHunk: string | null; goodHunk: string }> = [];
      for (const [id, finding] of this.openFindings) {
        if (finding.epoch !== capturedEpoch || finding.filePath !== input.filePath) continue;
        if (finding.lineStart === 0 && diffText.length > 0) {
          const first = hunks[0];
          matched.push({
            finding,
            badHunk:
              first && first.removedLines.length > 0
                ? first.removedLines.join('\n').slice(0, 1200)
                : null,
            goodHunk: (first ? first.text : clipped.diff).slice(0, 1200),
          });
          this.openFindings.delete(id);
          continue;
        }
        const hit = hunks.find(
          (hunk) =>
            rangesOverlap(finding.lineStart, finding.lineEnd, hunk.oldStart, hunk.oldEnd) ||
            rangesOverlap(finding.lineStart, finding.lineEnd, hunk.newStart, hunk.newEnd)
        );
        if (!hit) continue;
        matched.push({
          finding,
          badHunk: hit.removedLines.length > 0 ? hit.removedLines.join('\n').slice(0, 1200) : null,
          goodHunk: hit.text.slice(0, 1200),
        });
        this.openFindings.delete(id);
      }

      if (matched.length === 0) return;
      const resolvedCommitSha =
        this.gitDiffFallback && this.cwd ? await this.gitCommand(['rev-parse', 'HEAD']) : null;
      for (const entry of matched) {
        await this.writeLine({
          ...envelope,
          event_type: 'finding_resolved',
          finding_id: entry.finding.findingId,
          status: 'candidate_resolved',
          resolved_turn_id: input.turnId,
          resolved_commit_sha: resolvedCommitSha,
          fix_edit_ids: [input.itemId],
          bad_hunk: entry.badHunk,
          good_hunk: entry.goodHunk,
        });
      }
    });
  }

  private findIntroducingEditId(filePath: string, line: number | null): string | null {
    const edits = this.recentFileEdits.get(filePath);
    if (!edits || edits.length === 0) return null;
    if (line === null) return edits.at(-1)?.itemId ?? null;
    for (let i = edits.length - 1; i >= 0; i -= 1) {
      const edit = edits[i]!;
      const hit = edit.hunks.some(
        (h) =>
          rangesOverlap(line, line, h.newStart, h.newEnd) ||
          rangesOverlap(line, line, h.oldStart, h.oldEnd)
      );
      if (hit) return edit.itemId;
    }
    return null;
  }

  private async trackToolErrorOutcome(input: {
    envelope: EventEnvelope;
    capturedEpoch: string;
    turnId: string;
    itemId: string;
    sourceEventType: 'verify_event' | 'tool_event' | 'mcp_tool_event';
    toolName: string;
    targetPath: string | null;
    callKey: string;
    isError: boolean;
    errorSnippet: string;
    errorSignatureInput: string;
  }): Promise<void> {
    if (this.epoch !== input.capturedEpoch) return;
    if (!input.isError) {
      this.recentToolErrors.delete(input.callKey);
      return;
    }
    const sigHash = sha256Short(`${input.callKey}\0${input.errorSignatureInput.slice(0, 200)}`);
    const existing = this.recentToolErrors.get(input.callKey);
    const streak: ToolErrorStreak =
      existing && existing.signatureHash === sigHash
        ? {
            signatureHash: sigHash,
            count: existing.count + 1,
            itemIds: [...existing.itemIds, input.itemId].slice(-10),
          }
        : { signatureHash: sigHash, count: 1, itemIds: [input.itemId] };
    this.recentToolErrors.delete(input.callKey);
    this.recentToolErrors.set(input.callKey, streak);
    while (this.recentToolErrors.size > RECENT_TOOL_ERROR_LIMIT) {
      const oldest = this.recentToolErrors.keys().next().value;
      if (oldest === undefined) break;
      this.recentToolErrors.delete(oldest);
    }
    if (streak.count < 2) return;
    await this.writeLine({
      ...input.envelope,
      event_type: 'repeated_tool_error',
      turn_id: input.turnId,
      item_id: input.itemId,
      source_event_type: input.sourceEventType,
      tool_name: input.toolName,
      target_path: input.targetPath,
      signature_hash: sigHash,
      repeat_count: streak.count,
      item_ids: [...streak.itemIds],
      error_snippet: input.errorSnippet.slice(0, 240),
    });
  }

  private async readPreEditFile(filePath: string): Promise<PreEditSnapshot> {
    if (!this.cwd || !filePath || filePath.startsWith('-')) return { status: 'unavailable' };
    try {
      const target = resolve(this.cwd, filePath);
      const info = await stat(target);
      if (!info.isFile() || info.size > FILE_HASH_MAX_BYTES) return { status: 'unavailable' };
      const content = await readFile(target, 'utf8');
      return { status: 'exists', text: content };
    } catch (error: unknown) {
      if ((error as NodeJS.ErrnoException)?.code === 'ENOENT') return { status: 'missing' };
      return { status: 'unavailable' };
    }
  }

  private async readUtf8FileIfSmall(filePath: string): Promise<string | null> {
    if (!this.cwd || !filePath || filePath.startsWith('-')) return null;
    try {
      const target = resolve(this.cwd, filePath);
      const info = await stat(target);
      if (!info.isFile() || info.size > FILE_HASH_MAX_BYTES) return null;
      return await readFile(target, 'utf8');
    } catch {
      return null;
    }
  }

  private readGitHeadFile(
    filePath: string
  ): Promise<{ found: true; text: string } | { found: false } | null> {
    if (!this.cwd || !filePath || filePath.startsWith('-')) return Promise.resolve(null);
    const cwd = this.cwd;
    const warnKey = 'git:show';
    return new Promise((done) => {
      let settled = false;
      let stdoutBytes = 0;
      const chunks: Buffer[] = [];
      const finish = (value: { found: true; text: string } | { found: false } | null) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        done(value);
      };
      let child: ReturnType<typeof spawn>;
      try {
        child = spawn('git', ['show', `HEAD:${filePath}`], {
          cwd,
          stdio: ['ignore', 'pipe', 'pipe'],
        });
      } catch (error: unknown) {
        this.warnOnce(warnKey, `git show failed to spawn: ${String(error)}`);
        finish(null);
        return;
      }
      const timer = setTimeout(() => {
        child.kill();
        this.warnOnce(warnKey, `git show timed out after ${GIT_TIMEOUT_MS}ms`);
        finish(null);
      }, GIT_TIMEOUT_MS);
      child.stdout?.on('data', (chunk: Buffer) => {
        stdoutBytes += chunk.length;
        if (stdoutBytes > GIT_MAX_BUFFER) {
          child.kill();
          this.warnOnce(warnKey, `git show output exceeded ${GIT_MAX_BUFFER} bytes`);
          finish(null);
          return;
        }
        chunks.push(chunk);
      });
      child.once('error', (error: unknown) => {
        this.warnOnce(warnKey, `git show failed: ${String(error)}`);
        finish(null);
      });
      child.once('close', (code) => {
        if (code === 128) {
          finish({ found: false });
          return;
        }
        if (code !== 0) {
          this.warnOnce(warnKey, `git show exited with code ${String(code)}`);
          finish(null);
          return;
        }
        finish({ found: true, text: Buffer.concat(chunks).toString('utf8') });
      });
    });
  }

  private readGitRemoteOrigin(): Promise<string | null> {
    return this.gitCommand(['remote', 'get-url', 'origin'], [2, 128]);
  }

  private readGitRepoRoot(): Promise<string | null> {
    return this.gitCommand(['rev-parse', '--show-toplevel'], [128]);
  }

  private async collectContextFingerprint(repoRoot: string | null): Promise<{
    instructions: ContextFileFingerprint[];
    skills: ContextFileFingerprint[];
    lint_configs: ContextFileFingerprint[];
    truncated: boolean;
  }> {
    const instructions: ContextFileFingerprint[] = [];
    const skills: ContextFileFingerprint[] = [];
    const lintConfigs: ContextFileFingerprint[] = [];
    const seen = new Set<string>();
    let truncated = false;

    const canonicalDir = async (dir: string): Promise<string> => {
      try {
        return await realpath(dir);
      } catch {
        return resolve(dir);
      }
    };
    const canonicalCwd = this.cwd ? await canonicalDir(this.cwd) : null;
    const baseRoot = repoRoot ? await canonicalDir(repoRoot) : canonicalCwd;
    const formatLocalPath = (absPath: string, externalPrefix: string | null): string => {
      if (baseRoot) {
        const rel = relative(baseRoot, absPath);
        if (rel && !rel.startsWith('..') && !isAbsolute(rel)) {
          return rel.replaceAll('\\', '/');
        }
      }
      return externalPrefix ?? basename(absPath);
    };

    const recordFile = async (
      target: ContextFileFingerprint[],
      absPath: string,
      labelPath: string
    ): Promise<boolean> => {
      const canonicalPath = await canonicalDir(absPath);
      if (seen.has(canonicalPath)) return false;
      const result = await this.hashExistingFile(canonicalPath);
      if (result.status === 'missing') return false;
      if (result.status === 'error') {
        truncated = true;
        this.warnOnce(
          `context_hash_failed:${labelPath}`,
          `failed to hash context file ${labelPath}: ${result.reason}`
        );
        return false;
      }
      seen.add(canonicalPath);
      target.push({ path: labelPath, sha256: result.sha256 });
      return true;
    };

    const scanSkillDir = async (dir: string, labelFor: (abs: string) => string): Promise<void> => {
      const tryRecordSkill = async (skillPath: string): Promise<void> => {
        if (skills.length >= MAX_CONTEXT_SKILLS) {
          const check = await this.hashExistingFile(await canonicalDir(skillPath));
          if (check.status !== 'missing') {
            truncated = true;
            this.warnOnce(
              'context_skills_cap',
              `context_fingerprint skills list exceeded ${MAX_CONTEXT_SKILLS}; remaining skills omitted`
            );
          }
          return;
        }
        await recordFile(skills, skillPath, labelFor(skillPath));
      };
      await tryRecordSkill(join(dir, 'SKILL.md'));
      let entries;
      try {
        entries = await readdir(dir, { withFileTypes: true });
      } catch {
        return;
      }
      for (const entry of entries) {
        if (!entry.isDirectory() && !entry.isSymbolicLink()) continue;
        await tryRecordSkill(join(dir, entry.name, 'SKILL.md'));
      }
    };

    if (canonicalCwd) {
      const walkedDirs: string[] = [];
      let current = canonicalCwd;
      let depth = 0;
      for (; depth < MAX_CONTEXT_WALK_DEPTH; depth += 1) {
        walkedDirs.push(current);
        if (baseRoot && current === baseRoot) break;
        const parent = dirname(current);
        if (parent === current) break;
        if (!baseRoot) break;
        const relToRoot = relative(baseRoot, parent);
        if (relToRoot.startsWith('..')) break;
        current = parent;
      }
      if (baseRoot && depth === MAX_CONTEXT_WALK_DEPTH && walkedDirs.at(-1) !== baseRoot) {
        truncated = true;
        this.warnOnce(
          'context_walk_depth',
          `context_fingerprint stopped walking toward repo root after ${MAX_CONTEXT_WALK_DEPTH} directories`
        );
      }

      for (const dir of walkedDirs) {
        for (const name of INSTRUCTION_FILENAMES) {
          const abs = join(dir, name);
          await recordFile(instructions, abs, formatLocalPath(abs, null));
        }
        for (const name of LINT_CONFIG_FILENAMES) {
          const abs = join(dir, name);
          await recordFile(lintConfigs, abs, formatLocalPath(abs, null));
        }
        const claudeSkillsDir = join(dir, '.claude', 'skills');
        await scanSkillDir(claudeSkillsDir, (abs) => formatLocalPath(abs, null));
      }
    }

    if (this.skillsDir) {
      const rootDir = resolve(this.skillsDir);
      await scanSkillDir(rootDir, (abs) => {
        const rel = relative(rootDir, abs).replaceAll('\\', '/');
        return formatLocalPath(abs, `skills:${rel}`);
      });
    }

    for (const pluginDirRaw of this.pluginDirs) {
      const pluginDir = resolve(pluginDirRaw);
      const pluginName = await resolvePluginLabel(pluginDir);
      const labelFor = (abs: string): string => {
        const rel = relative(pluginDir, abs).replaceAll('\\', '/');
        return formatLocalPath(abs, `plugin:${pluginName}/${rel}`);
      };
      await scanSkillDir(pluginDir, labelFor);
      await scanSkillDir(join(pluginDir, 'skills'), labelFor);
    }

    instructions.sort(compareByPath);
    skills.sort(compareByPath);
    lintConfigs.sort(compareByPath);
    return { instructions, skills, lint_configs: lintConfigs, truncated };
  }

  private async hashExistingFile(
    absPath: string
  ): Promise<
    { status: 'ok'; sha256: string } | { status: 'missing' } | { status: 'error'; reason: string }
  > {
    try {
      const info = await stat(absPath);
      if (!info.isFile()) return { status: 'missing' };
      if (info.size > FILE_HASH_MAX_BYTES) {
        return {
          status: 'error',
          reason: `file exceeds ${FILE_HASH_MAX_BYTES} bytes (${info.size})`,
        };
      }
      const content = await readFile(absPath);
      return { status: 'ok', sha256: sha256Hex(content) };
    } catch (error: unknown) {
      if ((error as NodeJS.ErrnoException)?.code === 'ENOENT') return { status: 'missing' };
      return { status: 'error', reason: String(error) };
    }
  }

  private async readFileSha256(filePath: string): Promise<string | null> {
    if (!this.cwd || !filePath || filePath.startsWith('-')) return null;
    try {
      const target = resolve(this.cwd, filePath);
      const info = await stat(target);
      if (!info.isFile() || info.size > FILE_HASH_MAX_BYTES) return null;
      const content = await readFile(target);
      return sha256Hex(content);
    } catch {
      return null;
    }
  }

  private gitCommand(
    args: string[],
    silentExitCodes: readonly number[] = []
  ): Promise<string | null> {
    if (!this.cwd) return Promise.resolve(null);
    return this.gitCommandIn(this.cwd, args, silentExitCodes);
  }

  private gitCommandIn(
    cwd: string,
    args: string[],
    silentExitCodes: readonly number[] = []
  ): Promise<string | null> {
    const warnKey = `git:${args[0] ?? 'cmd'}`;
    return new Promise((done) => {
      let settled = false;
      let stdoutBytes = 0;
      const chunks: Buffer[] = [];
      const finish = (value: string | null) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        done(value);
      };
      let child: ReturnType<typeof spawn>;
      try {
        child = spawn('git', args, { cwd, stdio: ['ignore', 'pipe', 'pipe'] });
      } catch (error: unknown) {
        this.warnOnce(warnKey, `git ${args[0]} failed to spawn: ${String(error)}`);
        finish(null);
        return;
      }
      const timer = setTimeout(() => {
        child.kill();
        this.warnOnce(warnKey, `git ${args[0]} timed out after ${GIT_TIMEOUT_MS}ms`);
        finish(null);
      }, GIT_TIMEOUT_MS);
      child.stdout?.on('data', (chunk: Buffer) => {
        stdoutBytes += chunk.length;
        if (stdoutBytes > GIT_MAX_BUFFER) {
          child.kill();
          this.warnOnce(warnKey, `git ${args[0]} output exceeded ${GIT_MAX_BUFFER} bytes`);
          finish(null);
          return;
        }
        chunks.push(chunk);
      });
      child.once('error', (error: unknown) => {
        this.warnOnce(warnKey, `git ${args[0]} failed: ${String(error)}`);
        finish(null);
      });
      child.once('close', (code) => {
        if (code !== null && silentExitCodes.includes(code)) {
          finish(null);
          return;
        }
        if (code !== 0) {
          this.warnOnce(warnKey, `git ${args[0]} exited with code ${String(code)}`);
          finish(null);
          return;
        }
        const trimmed = Buffer.concat(chunks).toString('utf8').trim();
        finish(trimmed.length > 0 ? trimmed : null);
      });
    });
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
    if (!this.dirReady) {
      await mkdir(dirname(this.path), { recursive: true, mode: 0o700 });
      this.dirReady = true;
    }
    try {
      const info = await stat(this.path);
      if (info.size >= this.maxBytes) {
        const archivePath = `${this.path}.1`;
        if (!this.warned.has('rotation_overwrite')) {
          try {
            await stat(archivePath);
            this.warnOnce(
              'rotation_overwrite',
              'log rotation overwrote existing .1 archive; oldest flight-recorder events were dropped'
            );
          } catch (error: unknown) {
            if ((error as NodeJS.ErrnoException)?.code !== 'ENOENT') throw error;
          }
        }
        await rename(this.path, archivePath);
      }
    } catch (error: unknown) {
      if ((error as NodeJS.ErrnoException)?.code !== 'ENOENT') throw error;
    }
    const scrubbed = scrubFlightRecorderSecrets(this.redactions.value(event));
    const file = await open(this.path, 'a', 0o600);
    try {
      await file.writeFile(`${JSON.stringify(scrubbed)}\n`);
    } finally {
      await file.close();
    }
  }
}
