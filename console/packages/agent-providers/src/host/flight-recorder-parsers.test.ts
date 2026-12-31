import { describe, expect, it } from 'vitest';
import {
  MAX_PARSED_CHECK_FAILURES,
  MAX_PARSER_INPUT_HEAD,
  MAX_PARSER_INPUT_TAIL,
  detectCommandTools,
  extractCommandPathArgs,
  parseCheckFailures,
} from './flight-recorder-parsers';

const identity = (p: string) => p.replace(/^\.\//, '');

describe('flight-recorder-parsers', () => {
  it('detects check tools from executable heads only and distinguishes subcommands', () => {
    expect([...detectCommandTools('uv run ruff check . && uv run mypy core/')].sort()).toEqual([
      'mypy',
      'ruff',
    ]);
    expect([...detectCommandTools('pnpm exec tsgo --noEmit')]).toEqual(['tsc']);
    expect([...detectCommandTools('cargo clippy --all-targets')]).toEqual(['clippy']);
    expect([...detectCommandTools('cargo test')]).toEqual(['cargo-test']);
    expect([...detectCommandTools('ruff format .')]).toEqual(['ruff-format']);
    expect([...detectCommandTools('cat ruff.toml')]).toEqual([]);
    expect([...detectCommandTools('grep -r mypy .')]).toEqual([]);
  });

  it('extracts explicit command path arguments and returns null for project-wide runs', () => {
    expect(extractCommandPathArgs('pytest tests/a.py::test_x -q', identity)).toEqual([
      'tests/a.py',
    ]);
    expect(extractCommandPathArgs('ruff check src/a.py src/b/', identity)).toEqual([
      'src/a.py',
      'src/b',
    ]);
    expect(extractCommandPathArgs('pytest .', identity)).toBeNull();
    expect(extractCommandPathArgs('mypy', identity)).toBeNull();
    expect(extractCommandPathArgs('ruff check -k foo', identity)).toBeNull();
  });

  it('parses ruff concise and full formats with ANSI escapes stripped', () => {
    const concise = '\u001b[31msrc/app.py:12:5: E501 Line too long (105 > 88)\u001b[0m\n';
    expect(parseCheckFailures('ruff check .', concise, identity)).toEqual({
      failures: [
        {
          tool: 'ruff',
          rule_id: 'E501',
          file_path: 'src/app.py',
          line: 12,
          col: 5,
          message: 'Line too long (105 > 88)',
        },
      ],
      truncated: false,
    });

    const full = ['F401 [*] `os` imported but unused', ' --> src/util.py:3:8', '  |'].join('\n');
    expect(parseCheckFailures('ruff check src/', full, identity).failures).toEqual([
      {
        tool: 'ruff',
        rule_id: 'F401',
        file_path: 'src/util.py',
        line: 3,
        col: 8,
        message: '[*] `os` imported but unused',
      },
    ]);
  });

  it('parses mypy, pyright, tsc, tsgo, oxlint, and eslint failures', () => {
    const mypyOut = 'core/mod.py:44:12: error: Incompatible types in assignment  [assignment]\n';
    expect(parseCheckFailures('mypy core/', mypyOut, identity).failures).toEqual([
      {
        tool: 'mypy',
        rule_id: 'assignment',
        file_path: 'core/mod.py',
        line: 44,
        col: 12,
        message: 'Incompatible types in assignment',
      },
    ]);

    const pyrightOut =
      '  core/mod.py:18:9 - error: Argument missing for parameter "x" (reportCallIssue)\n';
    expect(parseCheckFailures('pyright', pyrightOut, identity).failures).toEqual([
      {
        tool: 'pyright',
        rule_id: 'reportCallIssue',
        file_path: 'core/mod.py',
        line: 18,
        col: 9,
        message: 'Argument missing for parameter "x"',
      },
    ]);

    const tscOut = [
      "src/a.ts(10,3): error TS2322: Type 'string' is not assignable to type 'number'.",
      "src/b.ts:20:7 - error TS2339: Property 'foo' does not exist on type 'Bar'.",
    ].join('\n');
    expect(parseCheckFailures('tsgo --noEmit', tscOut, identity).failures).toEqual([
      {
        tool: 'tsc',
        rule_id: 'TS2322',
        file_path: 'src/a.ts',
        line: 10,
        col: 3,
        message: "Type 'string' is not assignable to type 'number'.",
      },
      {
        tool: 'tsc',
        rule_id: 'TS2339',
        file_path: 'src/b.ts',
        line: 20,
        col: 7,
        message: "Property 'foo' does not exist on type 'Bar'.",
      },
    ]);

    const oxlintOut = [
      '  × eslint(no-unused-vars): Variable `x` is declared but never used.',
      '    ╭─[src/host/foo.ts:15:7]',
    ].join('\n');
    expect(parseCheckFailures('oxlint .', oxlintOut, identity).failures).toEqual([
      {
        tool: 'oxlint',
        rule_id: 'eslint(no-unused-vars)',
        file_path: 'src/host/foo.ts',
        line: 15,
        col: 7,
        message: 'Variable `x` is declared but never used.',
      },
    ]);

    const eslintOut = [
      '/repo/src/index.ts',
      '  8:10  error  Unexpected any  @typescript-eslint/no-explicit-any',
    ].join('\n');
    expect(parseCheckFailures('eslint src/', eslintOut, identity).failures).toEqual([
      {
        tool: 'eslint',
        rule_id: '@typescript-eslint/no-explicit-any',
        file_path: '/repo/src/index.ts',
        line: 8,
        col: 10,
        message: 'Unexpected any',
      },
    ]);
  });

  it('parses pytest sections per test, vitest, and cargo/clippy with nullable file_path', () => {
    const pytestOut = [
      '_____ test_first _____',
      'tests/test_router.py:22: AssertionError',
      '_____ test_second _____',
      'tests/test_router.py:55: AssertionError',
      'FAILED tests/test_router.py::test_first - assert 1 == 2',
      'FAILED tests/test_router.py::test_second - assert 3 == 4',
      'FAILED tests/test_router.py::test_no_section - boom',
    ].join('\n');
    expect(parseCheckFailures('pytest tests/', pytestOut, identity).failures).toEqual([
      {
        tool: 'pytest',
        rule_id: 'tests/test_router.py::test_first',
        file_path: 'tests/test_router.py',
        line: 22,
        col: null,
        message: 'assert 1 == 2',
      },
      {
        tool: 'pytest',
        rule_id: 'tests/test_router.py::test_second',
        file_path: 'tests/test_router.py',
        line: 55,
        col: null,
        message: 'assert 3 == 4',
      },
      {
        tool: 'pytest',
        rule_id: 'tests/test_router.py::test_no_section',
        file_path: 'tests/test_router.py',
        line: null,
        col: null,
        message: 'boom',
      },
    ]);

    const vitestOut = [' FAIL  src/app.test.ts > renders heading', ' ❯ src/app.test.ts:27:14'].join(
      '\n'
    );
    expect(parseCheckFailures('vitest run', vitestOut, identity).failures).toEqual([
      {
        tool: 'vitest',
        rule_id: 'renders heading',
        file_path: 'src/app.test.ts',
        line: 27,
        col: 14,
        message: 'renders heading',
      },
    ]);

    const cargoOut = [
      'error[E0308]: mismatched types',
      ' --> src/main.rs:9:12',
      'test math::adds ... FAILED',
    ].join('\n');
    expect(parseCheckFailures('cargo test', cargoOut, identity).failures).toEqual([
      {
        tool: 'cargo-test',
        rule_id: 'E0308',
        file_path: 'src/main.rs',
        line: 9,
        col: 12,
        message: 'mismatched types',
      },
      {
        tool: 'cargo-test',
        rule_id: 'math::adds',
        file_path: null,
        line: null,
        col: null,
        message: 'math::adds failed',
      },
    ]);
  });

  it('caps oversized parser input and flags truncated', () => {
    const huge =
      'src/a.py:1:1: E501 First error\n' +
      'x'.repeat(MAX_PARSER_INPUT_HEAD + MAX_PARSER_INPUT_TAIL + 4096) +
      '\nsrc/b.py:2:1: E501 Last error\n';
    const result = parseCheckFailures('ruff check', huge, identity);
    expect(result.truncated).toBe(true);
    expect(result.failures.map((f) => f.file_path)).toEqual(['src/a.py', 'src/b.py']);
  });

  it('deduplicates identical failures and truncates past MAX_PARSED_CHECK_FAILURES', () => {
    const lines = [
      'src/a.py:1:1: E501 Too long',
      'src/a.py:1:1: E501 Too long',
      ...Array.from(
        { length: MAX_PARSED_CHECK_FAILURES + 10 },
        (_, i) => `src/a.py:${i + 2}:1: E501 Too long`
      ),
    ].join('\n');
    const result = parseCheckFailures('ruff check', lines, identity);
    expect(result.failures).toHaveLength(MAX_PARSED_CHECK_FAILURES);
    expect(result.truncated).toBe(true);
  });
});
