export const MAX_PARSED_CHECK_FAILURES = 50;

const MAX_FAILURE_MESSAGE = 240;
const ANSI_ESCAPE_RE = /\u001b\[[0-9;]*[A-Za-z]/g;

export type ParsedCheckFailure = {
  tool: string;
  rule_id: string | null;
  file_path: string;
  line: number | null;
  col: number | null;
  message: string;
};

export type ParsedCheckResult = {
  failures: ParsedCheckFailure[];
  truncated: boolean;
};

const TOOL_DETECTORS: ReadonlyArray<readonly [string, RegExp]> = [
  ['ruff', /\bruff\b/],
  ['mypy', /\bmypy\b/],
  ['pyright', /\bpyright\b/],
  ['tsc', /\b(?:tsc|tsgo)\b/],
  ['oxlint', /\boxlint\b/],
  ['eslint', /\beslint\b/],
  ['pytest', /\bpytest\b/],
  ['vitest', /\bvitest\b/],
  ['clippy', /\bclippy\b/],
  ['cargo', /\bcargo\s+(?:check|build|test|clippy)\b/],
];

const RUFF_CONCISE_RE = /^(.+?):(\d+):(\d+):\s+([A-Z]+\d+)\s+(.+)$/;
const RUFF_FULL_HEAD_RE = /^([A-Z]+\d+)\s+(.+)$/;
const ARROW_LOC_RE = /^\s*-->\s+(.+?):(\d+):(\d+)\s*$/;
const MYPY_RE = /^(.+?):(\d+)(?::(\d+))?:\s+error:\s+(.+?)(?:\s+\[([a-z0-9-]+)\])?\s*$/;
const PYRIGHT_RE = /^\s*(.+?):(\d+):(\d+)\s+-\s+error:\s+(.+?)(?:\s+\(([A-Za-z0-9_]+)\))?\s*$/;
const TSC_PAREN_RE = /^(.+?)\((\d+),(\d+)\):\s+error\s+(TS\d+):\s+(.+)$/;
const TSC_COLON_RE = /^(.+?):(\d+):(\d+)\s+-\s+error\s+(TS\d+):\s+(.+)$/;
const OXLINT_HEAD_RE = /^\s*[×x]\s+(?:([a-z0-9_-]+\([^)]+\)|[a-z0-9_-]+\/[a-z0-9_-]+)):\s*(.+)$/i;
const OXLINT_LOC_RE = /[╭┌─|]\s*\[(.+?):(\d+):(\d+)\]/;
const ESLINT_FILE_RE = /^(\/[^\s]+|\.{0,2}\/?[^\s]+\.[A-Za-z0-9]+)$/;
const ESLINT_ISSUE_RE = /^\s*(\d+):(\d+)\s+error\s+(.+?)(?:\s{2,}([@A-Za-z0-9_/-]+))?\s*$/;
const PYTEST_FAILED_RE = /^FAILED\s+([^:\s]+)(?:::(\S+))?(?:\s+-\s+(.+))?$/;
const PYTEST_LOC_RE = /^([^:\s]+\.py):(\d+):\s+(?:\w*Error|AssertionError|Exception)\b/;
const VITEST_FAIL_RE = /^\s*FAIL\s+([^>\s]+)\s+>\s+(.+)$/;
const VITEST_LOC_RE = /^\s*❯\s+(.+?):(\d+):(\d+)\s*$/;
const CARGO_ERR_RE = /^error(?:\[([A-Za-z0-9_]+)\])?:\s+(.+)$/;
const CARGO_TEST_FAIL_RE = /^test\s+(\S+)\s+\.\.\.\s+FAILED\s*$/;

function stripAnsi(text: string): string {
  return text.replace(ANSI_ESCAPE_RE, '');
}

function parseIntOrNull(raw: string | undefined): number | null {
  if (!raw) return null;
  const parsed = Number.parseInt(raw, 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

function trimMessage(msg: string): string {
  const cleaned = msg.trim().replace(/\s+/g, ' ');
  return cleaned.length <= MAX_FAILURE_MESSAGE
    ? cleaned
    : `${cleaned.slice(0, MAX_FAILURE_MESSAGE - 1)}…`;
}

/** Returns normalized lint/typecheck/test tool names referenced in `command`. */
export function detectCommandTools(command: string): Set<string> {
  const tools = new Set<string>();
  for (const [name, pattern] of TOOL_DETECTORS) {
    if (pattern.test(command)) tools.add(name);
  }
  return tools;
}

/**
 * Extracts structured failures (tool, rule ID, file path, line/col, message)
 * from lint, typecheck, and test output. Deduplicates entries and bounds output
 * to `MAX_PARSED_CHECK_FAILURES`, setting `truncated: true` when any are dropped.
 */
export function parseCheckFailures(
  command: string,
  output: string,
  normalizePath: (filePath: string) => string
): ParsedCheckResult {
  if (!output) return { failures: [], truncated: false };
  const tools = detectCommandTools(command);
  const lines = stripAnsi(output).split(/\r?\n/);
  const raw: ParsedCheckFailure[] = [];

  const push = (
    tool: string,
    ruleId: string | null,
    rawPath: string,
    line: number | null,
    col: number | null,
    message: string
  ): void => {
    const filePath = normalizePath(rawPath.trim());
    if (!filePath) return;
    raw.push({
      tool,
      rule_id: ruleId ? ruleId.trim() : null,
      file_path: filePath,
      line,
      col,
      message: trimMessage(message),
    });
  };

  if (tools.has('ruff') || tools.size === 0) {
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i] ?? '';
      const concise = RUFF_CONCISE_RE.exec(line);
      if (concise?.[1] && concise[4] && concise[5]) {
        push(
          'ruff',
          concise[4],
          concise[1],
          parseIntOrNull(concise[2]),
          parseIntOrNull(concise[3]),
          concise[5]
        );
        continue;
      }
      if (tools.has('ruff')) {
        const head = RUFF_FULL_HEAD_RE.exec(line);
        const arrow = ARROW_LOC_RE.exec(lines[i + 1] ?? '');
        if (head?.[1] && head[2] && arrow?.[1]) {
          push(
            'ruff',
            head[1],
            arrow[1],
            parseIntOrNull(arrow[2]),
            parseIntOrNull(arrow[3]),
            head[2]
          );
          i += 1;
        }
      }
    }
  }

  if (tools.has('mypy') || tools.size === 0) {
    for (const line of lines) {
      const match = MYPY_RE.exec(line);
      if (match?.[1] && match[4]) {
        push(
          'mypy',
          match[5] ?? null,
          match[1],
          parseIntOrNull(match[2]),
          parseIntOrNull(match[3]),
          match[4]
        );
      }
    }
  }

  if (tools.has('pyright') || tools.size === 0) {
    for (const line of lines) {
      const match = PYRIGHT_RE.exec(line);
      if (match?.[1] && match[4]) {
        push(
          'pyright',
          match[5] ?? null,
          match[1],
          parseIntOrNull(match[2]),
          parseIntOrNull(match[3]),
          match[4]
        );
      }
    }
  }

  if (tools.has('tsc') || tools.size === 0) {
    for (const line of lines) {
      const match = TSC_PAREN_RE.exec(line) ?? TSC_COLON_RE.exec(line);
      if (match?.[1] && match[4] && match[5]) {
        push(
          'tsc',
          match[4],
          match[1],
          parseIntOrNull(match[2]),
          parseIntOrNull(match[3]),
          match[5]
        );
      }
    }
  }

  if (tools.has('oxlint') || tools.size === 0) {
    for (let i = 0; i < lines.length; i += 1) {
      const head = OXLINT_HEAD_RE.exec(lines[i] ?? '');
      if (!head?.[1] || !head[2]) continue;
      const loc = OXLINT_LOC_RE.exec(lines[i + 1] ?? '');
      if (loc?.[1]) {
        push('oxlint', head[1], loc[1], parseIntOrNull(loc[2]), parseIntOrNull(loc[3]), head[2]);
        i += 1;
      }
    }
  }

  if (tools.has('eslint')) {
    let currentFile: string | null = null;
    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      if (!line.startsWith(' ') && ESLINT_FILE_RE.test(trimmed)) {
        currentFile = trimmed;
        continue;
      }
      if (!currentFile) continue;
      const issue = ESLINT_ISSUE_RE.exec(line);
      if (issue?.[3]) {
        push(
          'eslint',
          issue[4] ?? null,
          currentFile,
          parseIntOrNull(issue[1]),
          parseIntOrNull(issue[2]),
          issue[3]
        );
      }
    }
  }

  if (tools.has('pytest') || tools.size === 0) {
    const fileLines = new Map<string, number>();
    for (const line of lines) {
      const loc = PYTEST_LOC_RE.exec(line);
      if (loc?.[1]) {
        const key = normalizePath(loc[1]);
        const lineNum = parseIntOrNull(loc[2]);
        if (key && lineNum !== null && !fileLines.has(key)) fileLines.set(key, lineNum);
      }
    }
    for (const line of lines) {
      const match = PYTEST_FAILED_RE.exec(line.trim());
      if (!match?.[1]) continue;
      const normFile = normalizePath(match[1]);
      const nodeId = match[2] ? `${normFile}::${match[2]}` : normFile;
      push(
        'pytest',
        nodeId,
        match[1],
        fileLines.get(normFile) ?? null,
        null,
        match[3] ?? 'test failed'
      );
    }
  }

  if (tools.has('vitest') || tools.size === 0) {
    for (let i = 0; i < lines.length; i += 1) {
      const match = VITEST_FAIL_RE.exec(lines[i] ?? '');
      if (!match?.[1] || !match[2]) continue;
      let lineNum: number | null = null;
      let colNum: number | null = null;
      for (let j = i + 1; j < Math.min(lines.length, i + 15); j += 1) {
        const loc = VITEST_LOC_RE.exec(lines[j] ?? '');
        if (loc?.[1]) {
          lineNum = parseIntOrNull(loc[2]);
          colNum = parseIntOrNull(loc[3]);
          break;
        }
      }
      push('vitest', match[2].trim(), match[1], lineNum, colNum, match[2]);
    }
  }

  if (tools.has('cargo') || tools.has('clippy')) {
    const toolLabel = tools.has('clippy') ? 'clippy' : 'cargo';
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i] ?? '';
      const err = CARGO_ERR_RE.exec(line);
      if (err?.[2]) {
        const arrow = ARROW_LOC_RE.exec(lines[i + 1] ?? '');
        if (arrow?.[1]) {
          push(
            toolLabel,
            err[1] ?? null,
            arrow[1],
            parseIntOrNull(arrow[2]),
            parseIntOrNull(arrow[3]),
            err[2]
          );
          i += 1;
          continue;
        }
      }
      const testFail = CARGO_TEST_FAIL_RE.exec(line.trim());
      if (testFail?.[1]) {
        push('cargo', testFail[1], 'cargo-test', null, null, `${testFail[1]} failed`);
      }
    }
  }

  const seen = new Set<string>();
  const deduped: ParsedCheckFailure[] = [];
  let truncated = false;
  for (const failure of raw) {
    const key = `${failure.tool}\0${failure.rule_id ?? ''}\0${failure.file_path}\0${failure.line ?? ''}`;
    if (seen.has(key)) continue;
    seen.add(key);
    if (deduped.length >= MAX_PARSED_CHECK_FAILURES) {
      truncated = true;
      break;
    }
    deduped.push(failure);
  }
  return { failures: deduped, truncated };
}
