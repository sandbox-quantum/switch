import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { main, parseCases, providerResult, tableMarkdown } from './conformance-report';

const PASSED = `<?xml version="1.0" encoding="UTF-8" ?>
<testsuites name="vitest tests" tests="4">
    <testsuite name="src/kiro/kiro.integration.test.ts" tests="4">
        <testcase classname="src/kiro/kiro.integration.test.ts" name="kiro conformance &gt; simple-turn" time="4.2">
        </testcase>
        <testcase classname="src/kiro/kiro.integration.test.ts" name="kiro conformance &gt; interrupt" time="9.1">
            <failure message="expected &apos;completed&apos; to be &apos;interrupted&apos;&#10;stack" type="AssertionError">stack</failure>
        </testcase>
        <testcase classname="src/kiro/kiro.integration.test.ts" name="kiro conformance &gt; user-input" time="0">
            <skipped/>
        </testcase>
        <testcase classname="src/kiro/kiro.integration.test.ts" name="kiro conformance &gt; resume" time="3"/>
    </testsuite>
</testsuites>`;

// What vitest writes when the suite's beforeAll throws: every scenario
// skipped, and one failed case named after the suite.
const SIGN_IN_FAILED = `<?xml version="1.0" encoding="UTF-8" ?>
<testsuites name="vitest tests" tests="3" failures="1">
    <testsuite name="src/droid/droid.integration.test.ts" tests="3" failures="1" skipped="2">
        <testcase classname="src/droid/droid.integration.test.ts" name="droid conformance &gt; simple-turn" time="0">
            <skipped/>
        </testcase>
        <testcase classname="src/droid/droid.integration.test.ts" name="droid conformance &gt; resume" time="0">
            <skipped/>
        </testcase>
        <testcase classname="src/droid/droid.integration.test.ts" name="droid conformance" time="0.02">
            <failure message="droid unavailable (SWITCH_CONFORMANCE_STRICT=1): droid&apos;s sign-in check says unknown: A Factory API key was given, but droid doctor&apos;s auth check reported fail: Invalid API key" type="Error">
Error: droid unavailable
            </failure>
        </testcase>
    </testsuite>
</testsuites>`;

describe('conformance report', () => {
  it('reads each case with its outcome and the first line of a failure', () => {
    expect(parseCases(PASSED)).toEqual([
      { name: 'kiro conformance > simple-turn', status: 'pass', failure: null },
      {
        name: 'kiro conformance > interrupt',
        status: 'fail',
        failure: "expected 'completed' to be 'interrupted'",
      },
      { name: 'kiro conformance > user-input', status: 'skip', failure: null },
      { name: 'kiro conformance > resume', status: 'pass', failure: null },
    ]);
  });

  it('scores scenarios passed out of all of them, a skipped one included', () => {
    const result = providerResult('kiro', '3.0.0', PASSED);
    expect(result).toMatchObject({
      passed: 2,
      failed: 1,
      skipped: 1,
      scenarios: 4,
      suiteFailures: [],
    });
  });

  it('names a failed sign-in check, which fails the suite rather than a scenario', () => {
    const result = providerResult('droid', '1.5.0', SIGN_IN_FAILED);
    expect(result).toMatchObject({ passed: 0, failed: 0, skipped: 2, scenarios: 2 });
    expect(result.suiteFailures).toEqual([
      "droid conformance: droid unavailable (SWITCH_CONFORMANCE_STRICT=1): droid's sign-in check says unknown: A Factory API key was given, but droid doctor's auth check reported fail: Invalid API key",
    ]);
  });

  it('tables every provider: run, run without a result, and not run with the reason', () => {
    const table = tableMarkdown(
      [providerResult('kiro', '3.0.0', PASSED), providerResult('droid', '1.5.0', SIGN_IN_FAILED)],
      [{ provider: 'kiro' }, { provider: 'droid' }, { provider: 'pi' }],
      [{ provider: 'goose', reason: 'the repository secret PROVIDER_ENV_GOOSE is not set' }]
    );
    const rows = table.split('\n').filter((line) => line.startsWith('| ') && !line.includes('---'));
    expect(rows.slice(1)).toEqual([
      expect.stringMatching(
        /^\| ❌ \| droid \| 1\.5\.0 \| 0\/2 \| 2 \| droid conformance: .*sign-in check/
      ),
      '| ❌ | kiro | 3.0.0 | 2/4 | 1 | interrupt |',
      '| ❌ | pi | | no result | | its job failed before the suite reported |',
      '| ⏭️ | goose | | not run | | the repository secret PROVIDER_ENV_GOOSE is not set |',
    ]);
  });

  describe('from the command line', () => {
    let dir: string;
    afterEach(() => {
      vi.restoreAllMocks();
      rmSync(dir, { recursive: true, force: true });
    });

    it('writes a result the table reads back, and refuses a missing report', () => {
      dir = mkdtempSync(path.join(tmpdir(), 'conformance-report-'));
      const report = path.join(dir, 'junit.xml');
      writeFileSync(report, PASSED);
      const out = vi.spyOn(process.stdout, 'write').mockImplementation(() => true);
      main(['provider', 'kiro', '3.0.0', report, path.join(dir, 'kiro.json')]);
      expect(String(out.mock.calls[0]?.[0])).toContain(
        '### kiro 3.0.0: 2/4 conformance scenarios passed'
      );
      expect(JSON.parse(readFileSync(path.join(dir, 'kiro.json'), 'utf8')).passed).toBe(2);

      main(['table', dir, '[{"provider":"kiro"}]', '[]']);
      expect(String(out.mock.calls[1]?.[0])).toContain(
        '| ❌ | kiro | 3.0.0 | 2/4 | 1 | interrupt |'
      );

      expect(() =>
        main(['provider', 'kiro', '3.0.0', path.join(dir, 'none.xml'), path.join(dir, 'x.json')])
      ).toThrow(/the suite did not run/);
    });
  });
});
