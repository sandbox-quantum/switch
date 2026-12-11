/**
 * The scheduled conformance workflow's reports (provider-conformance.yml).
 *
 *     node --experimental-strip-types scripts/conformance-report.ts \
 *       provider <id> <version> <junit.xml> <result.json>
 *     node --experimental-strip-types scripts/conformance-report.ts \
 *       table <results dir> <providers run, as JSON> <providers not run, as JSON>
 *
 * `provider` reads one provider's vitest JUnit report, writes its result as
 * JSON for `table`, and prints the job's summary. The score is the README's:
 * conformance scenarios passed out of all of them, a skipped one included. A
 * missing report is an error: the suite did not get as far as running.
 *
 * `table` prints one row per provider from every result in the directory, a
 * row for each provider that was run but left no result (its job failed
 * before the suite reported), and one for each provider not run, with why.
 *
 * Self-contained (Node built-ins only), so Node runs it without a build.
 */
import { appendFileSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';

export type CaseStatus = 'pass' | 'fail' | 'skip';

export interface ReportCase {
  name: string;
  status: CaseStatus;
  /** The failure message, first line only; null unless the case failed. */
  failure: string | null;
}

export interface ProviderResult {
  provider: string;
  /** What the installed CLI reported as its version. */
  version: string;
  passed: number;
  failed: number;
  skipped: number;
  /** Conformance scenarios in the report. */
  scenarios: number;
  /** Failures outside a scenario: the suite's own setup, the sign-in check among them. */
  suiteFailures: string[];
  cases: ReportCase[];
}

export interface NotRun {
  provider: string;
  reason: string;
}

/** A provider the plan ran; only its id is read. */
export interface Ran {
  provider: string;
}

const ENTITIES: Record<string, string> = {
  '&lt;': '<',
  '&gt;': '>',
  '&quot;': '"',
  '&apos;': "'",
  '&amp;': '&',
};

function unescapeXml(text: string): string {
  return text.replace(/&(?:lt|gt|quot|apos|amp|#\d+|#x[0-9a-f]+);/gi, (entity) => {
    if (entity.startsWith('&#x')) return String.fromCodePoint(parseInt(entity.slice(3, -1), 16));
    if (entity.startsWith('&#')) return String.fromCodePoint(Number(entity.slice(2, -1)));
    return ENTITIES[entity] ?? entity;
  });
}

export function parseCases(xml: string): ReportCase[] {
  const pattern =
    /<testcase classname="[^"]*" name="([^"]*)" time="[^"]*"\s*(?:\/>|>([\s\S]*?)<\/testcase>)/g;
  return [...xml.matchAll(pattern)].map((match) => {
    const body = match[2] ?? '';
    const failed = /<(failure|error)\b/.test(body);
    const message = /<(?:failure|error)\b[^>]*\bmessage="([^"]*)"/.exec(body)?.[1];
    return {
      name: unescapeXml(match[1] ?? ''),
      status: failed ? 'fail' : /<skipped\b/.test(body) ? 'skip' : 'pass',
      failure: failed
        ? unescapeXml(message ?? 'failed')
            .split('\n')[0]!
            .slice(0, 300)
        : null,
    };
  });
}

export function providerResult(provider: string, version: string, xml: string): ProviderResult {
  const cases = parseCases(xml);
  const prefix = `${provider} conformance > `;
  const scenarios = cases.filter((each) => each.name.startsWith(prefix));
  const count = (status: CaseStatus) => scenarios.filter((each) => each.status === status).length;
  return {
    provider,
    version,
    passed: count('pass'),
    failed: count('fail'),
    skipped: count('skip'),
    scenarios: scenarios.length,
    suiteFailures: cases
      .filter((each) => each.status === 'fail' && !each.name.startsWith(prefix))
      .map((each) => `${each.name}: ${each.failure ?? 'failed'}`),
    cases,
  };
}

const cell = (text: string) => text.replace(/\|/g, '\\|').replace(/\n/g, ' ');

export function score(result: ProviderResult): string {
  return `${result.passed}/${result.scenarios}`;
}

const MARK: Record<CaseStatus, string> = { pass: '✅', fail: '❌', skip: '⏭️' };

export function providerMarkdown(result: ProviderResult): string {
  const rows = result.cases.map(
    (each) => `| ${MARK[each.status]} | ${cell(each.name)} | ${cell(each.failure ?? '')} |`
  );
  return [
    `### ${result.provider} ${result.version}: ${score(result)} conformance scenarios passed`,
    '',
    ...result.suiteFailures.map((failure) => `- ❌ ${cell(failure)}`),
    ...(result.suiteFailures.length > 0 ? [''] : []),
    '| | test | failure |',
    '|---|---|---|',
    ...rows,
    '',
  ].join('\n');
}

export function tableMarkdown(
  results: readonly ProviderResult[],
  ran: readonly Ran[],
  notRun: readonly NotRun[]
): string {
  const rows = [...results]
    .sort((a, b) => a.provider.localeCompare(b.provider))
    .map((result) => {
      const failing =
        result.suiteFailures.length > 0
          ? result.suiteFailures
          : result.cases
              .filter((each) => each.status === 'fail')
              .map((each) => each.name.split(' > ').at(-1) ?? each.name);
      const mark = result.failed > 0 || result.suiteFailures.length > 0 ? '❌' : '✅';
      return `| ${mark} | ${result.provider} | ${cell(result.version)} | ${score(result)} | ${result.skipped} | ${cell(failing.join('; '))} |`;
    });
  const reported = new Set(results.map((result) => result.provider));
  const lost = ran
    .filter((each) => !reported.has(each.provider))
    .map((each) => each.provider)
    .sort()
    .map(
      (provider) =>
        `| ❌ | ${provider} | | no result | | its job failed before the suite reported |`
    );
  const skipped = [...notRun]
    .sort((a, b) => a.provider.localeCompare(b.provider))
    .map((each) => `| ⏭️ | ${each.provider} | | not run | | ${cell(each.reason)} |`);
  return [
    '### Provider conformance',
    '',
    '| | provider | version | passed | skipped | failing |',
    '|---|---|---|---|---|---|',
    ...rows,
    ...lost,
    ...skipped,
    '',
  ].join('\n');
}

export function main(argv: readonly string[]): void {
  const [command, ...rest] = argv;
  if (command === 'provider') {
    const [provider, version, reportPath, resultPath] = rest;
    if (!provider || version === undefined || !reportPath || !resultPath) {
      throw new Error(
        'Usage: conformance-report.ts provider <id> <version> <junit.xml> <result.json>'
      );
    }
    let xml: string;
    try {
      xml = readFileSync(reportPath, 'utf8');
    } catch (error) {
      throw new Error(
        `No JUnit report at ${reportPath} (${error instanceof Error ? error.message : String(error)}): the suite did not run.`
      );
    }
    const result = providerResult(provider, version, xml);
    writeFileSync(resultPath, `${JSON.stringify(result, null, 2)}\n`);
    process.stdout.write(providerMarkdown(result));
    const output = process.env.GITHUB_OUTPUT;
    if (output) appendFileSync(output, `score=${score(result)}\n`);
    return;
  }
  if (command === 'table') {
    const [dir, ranJson, notRunJson] = rest;
    if (!dir || ranJson === undefined || notRunJson === undefined) {
      throw new Error(
        'Usage: conformance-report.ts table <results dir> <providers run, as JSON> <providers not run, as JSON>'
      );
    }
    const results = readdirSync(dir, { recursive: true, encoding: 'utf8' })
      .filter((file) => file.endsWith('.json'))
      .map((file) => JSON.parse(readFileSync(path.join(dir, file), 'utf8')) as ProviderResult);
    process.stdout.write(
      tableMarkdown(results, JSON.parse(ranJson) as Ran[], JSON.parse(notRunJson) as NotRun[])
    );
    return;
  }
  throw new Error('Usage: conformance-report.ts provider … | table …');
}

if (import.meta.url === `file://${process.argv[1]}`) {
  try {
    main(process.argv.slice(2));
  } catch (error) {
    console.error(error instanceof Error ? error.message : String(error));
    process.exitCode = 1;
  }
}
