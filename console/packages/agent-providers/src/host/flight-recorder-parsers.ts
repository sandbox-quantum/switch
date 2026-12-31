export const MAX_PARSED_CHECK_FAILURES = 50;
export const MAX_PARSER_INPUT_HEAD = 64 * 1024;
export const MAX_PARSER_INPUT_TAIL = 64 * 1024;
export const MAX_PARSER_LINE_LENGTH = 2048;

const MAX_FAILURE_MESSAGE = 240;
const ANSI_ESCAPE_RE = /\u001b\[[0-9;]*[A-Za-z]/g;
const ENV_ASSIGN_RE = /^[A-Za-z_][A-Za-z0-9_]*=.*$/;
const SHELL_SEGMENT_SPLIT_RE = /\s*(?:&&|\|\||;|\|)\s*/;

const VALUE_FLAGS = new Set([
  '-k',
  '-m',
  '-p',
  '-c',
  '-t',
  '--config',
  '--filter',
  '--dir',
  '--project',
  '--select',
  '--ignore',
  '--target-version',
  '--python-version',
  '--manifest-path',
  '--package',
]);

export type ParsedCheckFailure = {
  tool: string;
  rule_id: string | null;
  file_path: string | null;
  line: number | null;
  col: number | null;
  message: string;
};

export type ParsedCheckResult = {
  failures: ParsedCheckFailure[];
  truncated: boolean;
};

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
const PYTEST_SECTION_RE = /^_{3,}\s+(.+?)\s+_{3,}$/;
const PYTEST_LOC_RE = /^([^:\s]+\.py):(\d+):/;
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

function tokenizeSegment(segment: string): string[] {
  const tokens: string[] = [];
  const re = /"([^"]*)"|'([^']*)'|(\S+)/g;
  let match: RegExpExecArray | null;
  while ((match = re.exec(segment)) !== null) {
    tokens.push(match[1] ?? match[2] ?? match[3] ?? '');
  }
  return tokens;
}

function unwrapCommandTokens(tokens: string[]): { tool: string | null; rest: string[] } {
  let idx = 0;
  while (idx < tokens.length && ENV_ASSIGN_RE.test(tokens[idx] ?? '')) idx += 1;
  while (idx < tokens.length) {
    const tok = tokens[idx] ?? '';
    const next = tokens[idx + 1] ?? '';
    if (tok === 'uv' && next === 'run') {
      idx += 2;
      while (idx < tokens.length && (tokens[idx] ?? '').startsWith('-')) {
        const flag = tokens[idx] ?? '';
        idx += flag === '--project' || flag === '--directory' ? 2 : 1;
      }
      continue;
    }
    if ((tok === 'poetry' && next === 'run') || (tok === 'pnpm' && next === 'exec')) {
      idx += 2;
      continue;
    }
    if (tok === 'pnpm') {
      let j = idx + 1;
      while (j < tokens.length && (tokens[j] ?? '').startsWith('-')) {
        const flag = tokens[j] ?? '';
        j += flag === '--dir' || flag === '--filter' || flag === '-C' ? 2 : 1;
      }
      if (tokens[j] === 'exec') {
        idx = j + 1;
        continue;
      }
    }
    if (tok === 'npx') {
      idx += 1;
      continue;
    }
    if ((tok === 'python3' || tok === 'python') && next === '-m') {
      idx += 2;
      continue;
    }
    break;
  }

  const head = tokens[idx];
  if (!head) return { tool: null, rest: [] };
  const exe = head.split('/').at(-1) ?? head;
  const arg1 = tokens[idx + 1] ?? '';

  if (exe === 'ruff') {
    if (arg1 === 'format') return { tool: 'ruff-format', rest: tokens.slice(idx + 2) };
    if (arg1 === 'check') return { tool: 'ruff', rest: tokens.slice(idx + 2) };
    return { tool: 'ruff', rest: tokens.slice(idx + 1) };
  }
  if (exe === 'cargo') {
    if (arg1 === 'clippy') return { tool: 'clippy', rest: tokens.slice(idx + 2) };
    if (arg1 === 'test') return { tool: 'cargo-test', rest: tokens.slice(idx + 2) };
    if (arg1 === 'check' || arg1 === 'build') return { tool: 'cargo', rest: tokens.slice(idx + 2) };
    return { tool: null, rest: [] };
  }
  if (exe === 'tsc' || exe === 'tsgo') return { tool: 'tsc', rest: tokens.slice(idx + 1) };
  if (
    exe === 'mypy' ||
    exe === 'pyright' ||
    exe === 'oxlint' ||
    exe === 'eslint' ||
    exe === 'pytest' ||
    exe === 'vitest'
  ) {
    const rest = tokens.slice(idx + 1);
    if (exe === 'vitest' && rest[0] === 'run') return { tool: 'vitest', rest: rest.slice(1) };
    return { tool: exe, rest };
  }
  return { tool: null, rest: [] };
}

/**
 * Returns normalized lint/typecheck/test tools invoked as the executable head
 * of shell segments in `command`, distinguishing subcommands like `ruff format`
 * from `ruff check` and ignoring bare mentions inside args such as `cat ruff.toml`.
 */
export function detectCommandTools(command: string): Set<string> {
  const tools = new Set<string>();
  for (const segment of command.split(SHELL_SEGMENT_SPLIT_RE)) {
    const { tool } = unwrapCommandTokens(tokenizeSegment(segment));
    if (tool) tools.add(tool);
  }
  return tools;
}

/**
 * Extracts explicit path-like positional arguments passed to check commands.
 * Returns `null` when the command runs project-wide (no explicit path args or
 * `.` / `./`), meaning callers should not restrict failure closure by path.
 */
export function extractCommandPathArgs(
  command: string,
  normalizePath: (filePath: string) => string
): string[] | null {
  const collected: string[] = [];
  let sawCheckTool = false;

  for (const segment of command.split(SHELL_SEGMENT_SPLIT_RE)) {
    const { tool, rest } = unwrapCommandTokens(tokenizeSegment(segment));
    if (!tool) continue;
    sawCheckTool = true;

    const segmentPaths: string[] = [];
    for (let i = 0; i < rest.length; i += 1) {
      const tok = rest[i] ?? '';
      if (tok === '--') break;
      if (tok.startsWith('-')) {
        if (VALUE_FLAGS.has(tok) && !tok.includes('=')) i += 1;
        continue;
      }
      if (tok === '.' || tok === './') return null;
      const baseArg = tok.split('::')[0] ?? tok;
      if (baseArg.includes('/') || baseArg.includes('\\') || /\.[A-Za-z0-9]{1,8}$/.test(baseArg)) {
        const norm = normalizePath(baseArg).replace(/\/+$/, '');
        if (norm && norm !== '.') segmentPaths.push(norm);
      }
    }
    if (segmentPaths.length === 0) return null;
    collected.push(...segmentPaths);
  }

  if (!sawCheckTool || collected.length === 0) return null;
  return [...new Set(collected)];
}

function capParserOutput(output: string): { text: string; truncated: boolean } {
  if (output.length <= MAX_PARSER_INPUT_HEAD + MAX_PARSER_INPUT_TAIL) {
    return { text: output, truncated: false };
  }
  return {
    text: `${output.slice(0, MAX_PARSER_INPUT_HEAD)}\n${output.slice(-MAX_PARSER_INPUT_TAIL)}`,
    truncated: true,
  };
}

/**
 * Extracts structured failures (tool, rule ID, file path, line/col, message)
 * from lint, typecheck, and test output. Caps input size and line length,
 * deduplicates entries, and bounds output to `MAX_PARSED_CHECK_FAILURES`.
 */
export function parseCheckFailures(
  command: string,
  output: string,
  normalizePath: (filePath: string) => string
): ParsedCheckResult {
  if (!output) return { failures: [], truncated: false };
  const tools = detectCommandTools(command);
  const capped = capParserOutput(output);
  const lines = stripAnsi(capped.text)
    .split(/\r?\n/)
    .map((line) =>
      line.length > MAX_PARSER_LINE_LENGTH ? line.slice(0, MAX_PARSER_LINE_LENGTH) : line
    );
  const raw: ParsedCheckFailure[] = [];

  const push = (
    tool: string,
    ruleId: string | null,
    rawPath: string | null,
    line: number | null,
    col: number | null,
    message: string
  ): void => {
    let filePath: string | null = null;
    if (rawPath !== null) {
      const normalized = normalizePath(rawPath.trim());
      if (!normalized) return;
      filePath = normalized;
    }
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
    const sectionLocations = new Map<string, { file: string; line: number }>();
    let currentSection: string | null = null;
    for (const line of lines) {
      const sec = PYTEST_SECTION_RE.exec(line.trim());
      if (sec?.[1]) {
        currentSection = sec[1].trim();
        continue;
      }
      if (!currentSection || sectionLocations.has(currentSection)) continue;
      const loc = PYTEST_LOC_RE.exec(line);
      if (loc?.[1]) {
        const lineNum = parseIntOrNull(loc[2]);
        if (lineNum !== null) {
          sectionLocations.set(currentSection, { file: normalizePath(loc[1]), line: lineNum });
        }
      }
    }
    for (const line of lines) {
      const match = PYTEST_FAILED_RE.exec(line.trim());
      if (!match?.[1]) continue;
      const normFile = normalizePath(match[1]);
      const testNode = match[2] ?? null;
      const nodeId = testNode ? `${normFile}::${testNode}` : normFile;
      let lineNum: number | null = null;
      if (testNode) {
        const normalizedNode = testNode.replaceAll('::', '.');
        const shortName = testNode.split('::').at(-1) ?? testNode;
        for (const candidate of [testNode, normalizedNode, shortName]) {
          const hit = sectionLocations.get(candidate);
          if (hit && hit.file === normFile) {
            lineNum = hit.line;
            break;
          }
        }
      }
      push('pytest', nodeId, match[1], lineNum, null, match[3] ?? 'test failed');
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

  if (tools.has('cargo') || tools.has('cargo-test') || tools.has('clippy')) {
    const toolLabel = tools.has('clippy')
      ? 'clippy'
      : tools.has('cargo-test')
        ? 'cargo-test'
        : 'cargo';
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
        push('cargo-test', testFail[1], null, null, null, `${testFail[1]} failed`);
      }
    }
  }

  const seen = new Set<string>();
  const deduped: ParsedCheckFailure[] = [];
  let truncated = capped.truncated;
  for (const failure of raw) {
    const key = `${failure.tool}\0${failure.rule_id ?? ''}\0${failure.file_path ?? ''}\0${failure.line ?? ''}`;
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
