import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import {
  compareVersions,
  installPrefix,
  isNewer,
  latestRelease,
  onSameLine,
  releaseLine,
  releasesRepository,
  UnreadableVersionError,
} from './update';

function release(tag: string, extra: Partial<{ draft: boolean; prerelease: boolean }> = {}) {
  const version = tag.replace('switch-agent-controller-v', '');
  return {
    tag_name: tag,
    draft: false,
    prerelease: false,
    ...extra,
    assets: [
      {
        name: `switch-agent-controller-${version}.tgz`,
        browser_download_url: `https://example.invalid/${tag}/switch-agent-controller-${version}.tgz`,
      },
    ],
  };
}

const answering = (body: unknown, status = 200) =>
  (async () => new Response(JSON.stringify(body), { status })) as unknown as typeof fetch;

describe('version order and release lines, against the vectors the server reads too', () => {
  const vectors = JSON.parse(
    readFileSync(
      new URL('../../../../properties/contracts/controller-release-vectors.json', import.meta.url),
      'utf8'
    )
  ) as {
    order: { a: string; b: string; order: -1 | 0 | 1 | null }[];
    lines: { version: string | null; line: 'stable' | 'prerelease' | null }[];
    named: { running: string | null; named: string; named_to_it: boolean }[];
  };

  it.each(vectors.order)('$a against $b: $order', ({ a, b, order }) => {
    if (order === null) expect(() => compareVersions(a, b)).toThrow(UnreadableVersionError);
    else expect(Math.sign(compareVersions(a, b))).toBe(order);
  });

  it.each(vectors.lines)('$version is on the $line line', ({ version, line }) => {
    expect(releaseLine(version)).toBe(line);
  });

  it.each(vectors.named)(
    'a controller on $running is named $named: $named_to_it',
    ({ running, named, named_to_it }) => {
      expect(onSameLine(running, named)).toBe(named_to_it);
    }
  );
});

describe('isNewer', () => {
  it('compares x.y.z numerically, and never ranks a version it cannot read', () => {
    expect(isNewer('0.10.0', '0.9.9')).toBe(true);
    expect(isNewer('1.0.0', '1.0.0')).toBe(false);
    expect(isNewer('0.9.0', '0.10.0')).toBe(false);
    expect(isNewer('1.0', '0.1.0')).toBe(false);
    expect(isNewer('1.0.0+build.1', '0.1.0')).toBe(false);
    expect(isNewer('0.1.0', 'main')).toBe(false);
  });

  it('ranks a dev build after the release before it and before its own base', () => {
    expect(isNewer('0.31.1-dev.412.gabc1234', '0.31.0')).toBe(true);
    expect(isNewer('0.31.1', '0.31.1-dev.412.gabc1234')).toBe(true);
    expect(isNewer('0.31.1-dev.412.gabc1234', '0.31.1')).toBe(false);
    expect(isNewer('0.31.1-dev.12.g0000000', '0.31.1-dev.3.gfffffff')).toBe(true);
    expect(isNewer('0.31.1-dev.3.gfffffff', '0.31.1-dev.12.g0000000')).toBe(false);
    expect(isNewer('0.31.1-rc.1', '0.31.1-dev.99.g1')).toBe(true);
    expect(isNewer('1.0.0-alpha.1', '1.0.0-alpha')).toBe(true);
    expect(isNewer('1.0.0-alpha', '1.0.0-alpha')).toBe(false);
  });
});

describe('compareVersions', () => {
  it('ranks canary builds by their number, and before the release they preview', () => {
    expect(compareVersions('0.32.0-canary.3', '0.32.0-canary.2')).toBeGreaterThan(0);
    expect(compareVersions('0.32.0-canary.10', '0.32.0-canary.9')).toBeGreaterThan(0);
    expect(compareVersions('0.32.0-canary.rc.1', '0.32.0-canary.9')).toBeGreaterThan(0);
    expect(compareVersions('0.32.0', '0.32.0-canary.10')).toBeGreaterThan(0);
    expect(compareVersions('0.32.0-canary.1', '0.31.5')).toBeGreaterThan(0);
    expect(compareVersions('0.32.0-canary.2', '0.32.0-canary.3')).toBeLessThan(0);
    expect(compareVersions('0.32.0-canary.2', '0.32.0-canary.2')).toBe(0);
  });

  it('says which version it cannot read, rather than ranking it', () => {
    for (const [candidate, current, unreadable] of [
      ['0.32.0', '1.2', '1.2'],
      ['0.32.0', '0.31.0+build.5', '0.31.0+build.5'],
      ['0.32.0', '0.31.0-canary_1', '0.31.0-canary_1'],
      ['v0.32.0', '0.31.0', 'v0.32.0'],
    ] as const) {
      let thrown: unknown;
      try {
        compareVersions(candidate, current);
      } catch (error) {
        thrown = error;
      }
      expect(thrown).toBeInstanceOf(UnreadableVersionError);
      expect((thrown as UnreadableVersionError).version).toBe(unreadable);
      expect((thrown as Error).message).toBe(
        `'${unreadable}' is not a version this controller can compare: it is not x.y.z or x.y.z-<prerelease>.`
      );
    }
  });
});

describe('latestRelease', () => {
  it('picks the highest controller release, leaving out other products, drafts and prereleases', async () => {
    const latest = await latestRelease(
      answering([
        release('switch-agent-controller-v0.2.0'),
        release('switch-agent-controller-v0.10.0'),
        release('switch-agent-controller-v0.11.0', { prerelease: true }),
        release('switch-agent-controller-v0.14.0-dev.3.gabc1234'),
        release('switch-agent-controller-v0.12.0', { draft: true }),
        { ...release('switch-v9.9.9'), tag_name: 'switch-v9.9.9' },
        { ...release('switch-agent-controller-v0.13.0'), assets: [] },
      ]),
      'owner/repo'
    );
    expect(latest).toEqual({
      version: '0.10.0',
      packageUrl:
        'https://example.invalid/switch-agent-controller-v0.10.0/switch-agent-controller-0.10.0.tgz',
    });
  });

  it('is null with no controller release, and fails loud when GitHub refuses', async () => {
    expect(await latestRelease(answering([]), 'owner/repo')).toBeNull();
    await expect(latestRelease(answering({}, 403), 'owner/repo')).rejects.toThrow(/403/);
  });
});

describe('releasesRepository', () => {
  it('defaults to the Switch repository and takes a fork named owner/name', () => {
    expect(releasesRepository({})).toBe('sandbox-quantum/switch');
    expect(
      releasesRepository({ SWITCH_CONTROLLER_RELEASES_REPOSITORY: 'someone/switch-fork' })
    ).toBe('someone/switch-fork');
    expect(() =>
      releasesRepository({ SWITCH_CONTROLLER_RELEASES_REPOSITORY: 'https://evil.invalid/x' })
    ).toThrow(/owner\/name/);
  });
});

describe('installPrefix', () => {
  it('is the folder npm installed the controller under', () => {
    expect(
      installPrefix(
        '/home/ada/.local/lib/node_modules/@switch-console/agent-controller/dist/cli.mjs'
      )
    ).toBe('/home/ada/.local');
    expect(
      installPrefix('/usr/lib/node_modules/@switch-console/agent-controller/dist/cli.mjs')
    ).toBe('/usr');
  });

  it('is null outside an npm global install', () => {
    expect(installPrefix('/work/switch/console/packages/agent-controller/dist/cli.mjs')).toBeNull();
  });
});
