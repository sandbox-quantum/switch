import { createHash } from 'node:crypto';
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  readlinkSync,
  rmSync,
  statSync,
  symlinkSync,
  utimesSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { ConfigurationError } from './errors';
import { silentLogger } from './log';
import { NO_TRUSTED_KEYS } from './release-signing';
import { packageDir } from './releases';
import {
  type ControllerReleaseTarget,
  downloadPackage,
  downloadVerified,
  type InstallRunner,
  installRelease,
  type NpmSetup,
  PrefixInstaller,
  readControllerRelease,
  type ReleaseInstaller,
  ReleasesDirInstaller,
  RETRY_AFTER_MS,
  SELF_UPDATE_OFF,
  START_FAILURE_HOLD_MS,
  type StartGuard,
  SelfUpdater,
  selfUpdateTurnedOff,
  type UpdateAttempt,
  type UpdateHost,
  unavailableInstaller,
} from './self-update';
import { signRelease, testSigningKey } from './testing/release-signing';

let dir: string;

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'self-update-'));
});

afterEach(() => {
  rmSync(dir, { recursive: true, force: true });
});

const SHA = 'a'.repeat(64);

describe('readControllerRelease', () => {
  it('is none when absent or null', () => {
    expect(readControllerRelease(undefined)).toEqual({ release: null, problem: null });
    expect(readControllerRelease(null)).toEqual({ release: null, problem: null });
  });

  it('reads a release, with its SHA-256 in lower case', () => {
    expect(
      readControllerRelease({
        version: '0.31.0',
        url: 'https://example.invalid/switch-agent-controller-0.31.0.tgz',
        sha256: SHA.toUpperCase(),
        extra: 'ignored',
      })
    ).toEqual({
      release: {
        version: '0.31.0',
        url: 'https://example.invalid/switch-agent-controller-0.31.0.tgz',
        sha256: SHA,
      },
      problem: null,
    });
  });

  it("reads a dev build's version", () => {
    const read = readControllerRelease({
      version: '0.31.1-dev.412.gabc1234',
      url: 'https://example.invalid/switch-agent-controller-0.31.1-dev.412.gabc1234.tgz',
      sha256: SHA,
    });
    expect(read.problem).toBeNull();
    expect(read.release?.version).toBe('0.31.1-dev.412.gabc1234');
  });

  it('treats a malformed one as none, and says why', () => {
    for (const raw of [
      'latest',
      { version: '0.31', url: 'https://example.invalid/a.tgz', sha256: SHA },
      { version: '0.31.0', url: 'ftp://example.invalid/a.tgz', sha256: SHA },
      { version: '0.31.0', url: 'http://example.invalid/a.tgz', sha256: SHA },
      { version: '0.31.0', url: 'https://example.invalid/a.tgz', sha256: 'abc' },
      { version: '../../etc', url: 'https://example.invalid/a.tgz', sha256: SHA },
      { version: '0.31.0-dev..1', url: 'https://example.invalid/a.tgz', sha256: SHA },
      { version: '0.31.0-dev/../x', url: 'https://example.invalid/a.tgz', sha256: SHA },
    ]) {
      const read = readControllerRelease(raw);
      expect(read.release).toBeNull();
      expect(read.problem).toBeTruthy();
    }
  });
});

const KEY = testSigningKey('release-test');
const KEYS = [KEY.trusted];

/**
 * Serves `body` at the package URL and, at `<url>.sig`, `signature` (by
 * default the release signature of `body` as `release` names it); 404 for it
 * when `signature` is null. Records the URLs fetched.
 */
function serving(
  body: Buffer | (() => Response),
  options: { headers?: Record<string, string>; signature?: string | null; version?: string } = {}
) {
  const fetched: string[] = [];
  const version = options.version ?? '0.31.0';
  const fetchImpl = (async (requested: string | URL | Request) => {
    const url = String(requested);
    fetched.push(url);
    if (url.endsWith('.sig')) {
      const signature =
        options.signature === undefined
          ? Buffer.isBuffer(body)
            ? signRelease(KEY, version, createHash('sha256').update(body).digest('hex'))
            : null
          : options.signature;
      return signature === null
        ? new Response('not found', { status: 404 })
        : new Response(signature, { status: 200 });
    }
    return Buffer.isBuffer(body)
      ? new Response(new Uint8Array(body), { status: 200, headers: options.headers ?? {} })
      : body();
  }) as typeof fetch;
  return { fetch: fetchImpl, fetched };
}

/** A body sent in chunks, with no Content-Length to go by. */
function streaming(chunks: Buffer[]): () => Response {
  return () =>
    new Response(
      new ReadableStream({
        start(controller) {
          for (const chunk of chunks) controller.enqueue(new Uint8Array(chunk));
          controller.close();
        },
      }),
      { status: 200 }
    );
}

function releaseOf(body: Buffer, version = '0.31.0'): ControllerReleaseTarget {
  return {
    version,
    url: `https://example.invalid/switch-agent-controller-${version}.tgz`,
    sha256: createHash('sha256').update(body).digest('hex'),
  };
}

describe('downloadVerified', () => {
  const download = (
    served: ReturnType<typeof serving>,
    release: ControllerReleaseTarget,
    keys = KEYS
  ) =>
    downloadVerified({
      fetch: served.fetch,
      release,
      keys,
      dir: join(dir, 'updates'),
      maxBytes: 1024,
      signal: null,
    });

  it('keeps a package whose SHA-256 is the one Switch named and whose signature verifies', async () => {
    const body = Buffer.from('a package');
    const served = serving(body);
    const file = await download(served, releaseOf(body));
    expect(readFileSync(file)).toEqual(body);
    expect(dirname(file)).toBe(join(dir, 'updates'));
    expect(served.fetched).toEqual([
      'https://example.invalid/switch-agent-controller-0.31.0.tgz',
      'https://example.invalid/switch-agent-controller-0.31.0.tgz.sig',
    ]);
  });

  it('deletes a package whose SHA-256 differs', async () => {
    const body = Buffer.from('a package');
    await expect(
      download(serving(Buffer.from('another package')), releaseOf(body))
    ).rejects.toThrow(/not the [0-9a-f]{64} Switch named/);
    expect(readdirSync(join(dir, 'updates'))).toEqual([]);
  });

  it('deletes a package with no signature', async () => {
    const body = Buffer.from('a package');
    await expect(download(serving(body, { signature: null }), releaseOf(body))).rejects.toThrow(
      /has no signature.*404.*was deleted/
    );
    expect(readdirSync(join(dir, 'updates'))).toEqual([]);
  });

  it('deletes a package signed by a key this controller does not trust', async () => {
    const body = Buffer.from('a package');
    const sha256 = createHash('sha256').update(body).digest('hex');
    const signature = signRelease(testSigningKey('someone-else'), '0.31.0', sha256);
    await expect(download(serving(body, { signature }), releaseOf(body))).rejects.toThrow(
      /does not verify.*\(release-test\).*was deleted/
    );
    expect(readdirSync(join(dir, 'updates'))).toEqual([]);
  });

  it('deletes a package whose signature is for another version', async () => {
    const body = Buffer.from('a package');
    // Switch names a signed 0.30.0 package as 0.31.0, and gives its true SHA-256.
    await expect(
      download(serving(body, { version: '0.30.0' }), releaseOf(body, '0.31.0'))
    ).rejects.toThrow(/does not verify switch-agent-controller 0.31.0/);
    expect(readdirSync(join(dir, 'updates'))).toEqual([]);
  });

  it('deletes a package when Switch and the signature agree on a SHA-256 the bytes do not have', async () => {
    const body = Buffer.from('a package');
    const tampered = Buffer.from('a package, tampered');
    await expect(
      download(
        serving(tampered, { signature: signRelease(KEY, '0.31.0', releaseOf(body).sha256) }),
        releaseOf(body)
      )
    ).rejects.toThrow(/not the [0-9a-f]{64} Switch named/);
    expect(readdirSync(join(dir, 'updates'))).toEqual([]);
  });

  it('downloads nothing while it trusts no signing key', async () => {
    const body = Buffer.from('a package');
    const served = serving(body);
    await expect(download(served, releaseOf(body), [])).rejects.toThrow(NO_TRUSTED_KEYS);
    expect(served.fetched).toEqual([]);
  });

  it('refuses a package larger than the cap, declared or sent', async () => {
    const body = Buffer.alloc(2048, 1);
    await expect(
      download(serving(body, { headers: { 'content-length': '2048' } }), releaseOf(body))
    ).rejects.toThrow(/2048 bytes, more than the 1024/);
    await expect(
      download(serving(streaming([body.subarray(0, 1000), body.subarray(1000)])), releaseOf(body))
    ).rejects.toThrow(/more than the 1024 bytes/);
    expect(readdirSync(join(dir, 'updates'))).toEqual([]);
  });

  it('fails loud when the server refuses', async () => {
    await expect(
      download(
        serving(() => new Response('gone', { status: 404 })),
        releaseOf(Buffer.from('x'))
      )
    ).rejects.toThrow(/404/);
  });
});

describe('downloadPackage', () => {
  it('refuses a URL that is not https, fetching nothing', async () => {
    const served = serving(Buffer.from('a package'));
    await expect(
      downloadPackage({
        fetch: served.fetch,
        url: 'http://example.invalid/switch-agent-controller-0.31.0.tgz',
        dir: join(dir, 'updates'),
        maxBytes: 1024,
        signal: null,
      })
    ).rejects.toThrow(/over https only/);
    expect(served.fetched).toEqual([]);
  });
});

describe('selfUpdateTurnedOff', () => {
  it('is off by the flag or SWITCH_CONTROLLER_SELF_UPDATE=off, on otherwise', () => {
    expect(selfUpdateTurnedOff(false, {})).toBe(false);
    expect(selfUpdateTurnedOff(false, { SWITCH_CONTROLLER_SELF_UPDATE: 'on' })).toBe(false);
    expect(selfUpdateTurnedOff(false, { SWITCH_CONTROLLER_SELF_UPDATE: '' })).toBe(false);
    expect(selfUpdateTurnedOff(false, { SWITCH_CONTROLLER_SELF_UPDATE: 'off' })).toBe(true);
    expect(selfUpdateTurnedOff(false, { SWITCH_CONTROLLER_SELF_UPDATE: ' OFF ' })).toBe(true);
    expect(selfUpdateTurnedOff(true, {})).toBe(true);
  });

  it('fails loud on a value it does not know', () => {
    expect(() => selfUpdateTurnedOff(false, { SWITCH_CONTROLLER_SELF_UPDATE: 'no' })).toThrow(
      ConfigurationError
    );
  });
});

/**
 * Stands in for npm and node: `install --global --prefix P <file>` installs
 * the release whose version the file holds into P; `node <cli> --version`
 * says the version of the release `cli` is in.
 */
function fakeNpm(options: { says?: string } = {}) {
  const calls: string[][] = [];
  const run: InstallRunner = async (file, args) => {
    calls.push([file, ...args]);
    if (args[0] === 'install') {
      const prefix = args[args.indexOf('--prefix') + 1]!;
      const version = readFileSync(args.at(-1)!, 'utf8').trim();
      const pkg = packageDir(prefix);
      mkdirSync(pkg, { recursive: true });
      writeFileSync(join(pkg, 'package.json'), JSON.stringify({ version }));
      writeFileSync(join(pkg, 'cli.mjs'), '');
      mkdirSync(join(prefix, 'bin'), { recursive: true });
      symlinkSync(
        '../lib/node_modules/switch-agent-controller/cli.mjs',
        join(prefix, 'bin', 'switch-agent-controller')
      );
      return { stdout: '' };
    }
    if (args[1] === '--version') {
      const cli = args[0]!;
      const pkg = cli.includes('/bin/') ? packageDir(dirname(dirname(cli))) : dirname(cli);
      const version = JSON.parse(readFileSync(join(pkg, 'package.json'), 'utf8')).version;
      return { stdout: `${options.says ?? version}\n` };
    }
    throw new Error(`Unexpected command ${file} ${args.join(' ')}`);
  };
  const setup: NpmSetup = {
    run,
    node: '/opt/node/bin/node',
    cacheDir: join(dir, 'npm-cache'),
    env: { PATH: '/usr/bin' },
  };
  return { setup, calls };
}

/** A downloaded package, as the fake npm reads it. */
function packageFile(version: string): string {
  const file = join(dir, `package-${version}.tgz`);
  writeFileSync(file, version);
  return file;
}

/** A release already in the releases directory, installed `ageS` seconds ago. */
function installed(releases: string, version: string, ageS: number): string {
  const prefix = join(releases, version);
  mkdirSync(packageDir(prefix), { recursive: true });
  writeFileSync(join(packageDir(prefix), 'package.json'), JSON.stringify({ version }));
  const at = new Date(Date.now() - ageS * 1000);
  utimesSync(prefix, at, at);
  return prefix;
}

describe.skipIf(process.platform === 'win32')('installRelease', () => {
  const release = { version: '0.31.0', url: 'https://example.invalid/c-0.31.0.tgz', sha256: SHA };

  function install(prefix: string, options: { says?: string; sha256?: string } = {}) {
    const npm = fakeNpm(options.says ? { says: options.says } : {});
    const fetched: string[] = [];
    const done = installRelease({
      release: { ...release, sha256: options.sha256 ?? SHA },
      prefix,
      npm: { run: npm.setup.run, node: npm.setup.node, env: npm.setup.env },
      download: async (named, into) => {
        fetched.push(named.sha256);
        const file = join(into, 'download.tgz');
        writeFileSync(file, named.version);
        return file;
      },
    });
    return { done, fetched, npm };
  }

  it('installs the release into a new owner-only base and says which CLI to run, leaving nothing else beside it', async () => {
    const parent = join(dir, 'base');
    const prefix = join(parent, 'package-0.31.0');
    expect(await install(prefix).done).toBe(join(packageDir(prefix), 'cli.mjs'));
    expect(JSON.parse(readFileSync(join(packageDir(prefix), 'package.json'), 'utf8')).version).toBe(
      '0.31.0'
    );
    expect(readdirSync(parent)).toEqual(['package-0.31.0']);
    expect(statSync(parent).mode & 0o777).toBe(0o700);

    // A retried setup: the same release is reused, the same version from another package replaced.
    const again = install(prefix);
    await again.done;
    expect(again.fetched).toEqual([]);
    const other = install(prefix, { sha256: 'c'.repeat(64) });
    await other.done;
    expect(other.fetched).toEqual(['c'.repeat(64)]);
    expect(readdirSync(parent)).toEqual(['package-0.31.0']);
  });

  it('leaves nothing behind when the download or the installed package is refused', async () => {
    const parent = join(dir, 'base');
    const prefix = join(parent, 'package-0.31.0');
    const npm = fakeNpm();
    await expect(
      installRelease({
        release,
        prefix,
        npm: { run: npm.setup.run, node: npm.setup.node, env: npm.setup.env },
        download: async () => {
          throw new Error(
            'The package has SHA-256 0000, not the one Switch named; it was deleted.'
          );
        },
      })
    ).rejects.toThrow(/not the one Switch named/);
    expect(readdirSync(parent)).toEqual([]);
    expect(npm.calls).toEqual([]);

    // npm has written <prefix>.partial by the time the version check fails.
    const wrong = install(prefix, { says: '0.29.0' });
    await expect(wrong.done).rejects.toThrow(/says it is 0.29.0, not 0.31.0/);
    expect(wrong.npm.calls.map((call) => call[1])).toEqual([
      'install',
      join(prefix + '.partial', 'bin', 'switch-agent-controller'),
    ]);
    expect(readdirSync(parent)).toEqual([]);
  });

  it('refuses a prefix that holds something else, or is a file', async () => {
    const prefix = join(dir, 'base', 'package-0.31.0');
    mkdirSync(prefix, { recursive: true });
    writeFileSync(join(prefix, 'something'), '');
    await expect(install(prefix).done).rejects.toThrow(/is not empty/);
    rmSync(prefix, { recursive: true });
    writeFileSync(prefix, '');
    await expect(install(prefix).done).rejects.toBeInstanceOf(ConfigurationError);
  });
});

describe.skipIf(process.platform === 'win32')('ReleasesDirInstaller', () => {
  it('installs beside the others, switches current, and keeps the previous release and one older', async () => {
    const releases = join(dir, 'releases');
    mkdirSync(releases);
    installed(releases, '0.28.0', 400);
    installed(releases, '0.29.0', 300);
    const previous = installed(releases, '0.30.0', 200);
    mkdirSync(join(releases, '0.27.0.partial'));
    symlinkSync(previous, join(releases, 'current'));
    const npm = fakeNpm();
    const installer = new ReleasesDirInstaller({ npm: npm.setup, releasesDir: releases });

    await installer.prepare('0.31.0', packageFile('0.31.0'), null);
    expect(readlinkSync(join(releases, 'current'))).toBe(previous);
    expect(existsSync(join(releases, '0.31.0.partial'))).toBe(false);
    await installer.activate('0.31.0');

    expect(readlinkSync(join(releases, 'current'))).toBe(join(releases, '0.31.0'));
    expect(readdirSync(releases).sort()).toEqual(['0.29.0', '0.30.0', '0.31.0', 'current']);
    expect(npm.calls[0]).toEqual([
      'npm',
      'install',
      '--global',
      '--ignore-scripts',
      '--prefix',
      join(releases, '0.31.0.partial'),
      join(dir, 'package-0.31.0.tgz'),
    ]);
    expect(npm.calls[1]).toEqual([
      '/opt/node/bin/node',
      join(releases, '0.31.0.partial', 'bin', 'switch-agent-controller'),
      '--version',
    ]);
  });

  // Root removes a folder it may not write anyway.
  it.skipIf(process.getuid?.() === 0)(
    'counts the switch as made once current has moved, logging a prune that fails',
    async () => {
      const releases = join(dir, 'releases');
      mkdirSync(releases);
      const previous = installed(releases, '0.30.0', 10);
      symlinkSync(previous, join(releases, 'current'));
      // A leftover the controller may not remove.
      const stuck = join(releases, '0.29.0.partial', 'locked');
      mkdirSync(stuck, { recursive: true });
      writeFileSync(join(stuck, 'file'), '');
      chmodSync(stuck, 0o500);
      const warned: string[] = [];
      const installer = new ReleasesDirInstaller({
        npm: fakeNpm().setup,
        releasesDir: releases,
        log: { ...silentLogger, warn: (message) => void warned.push(message) },
      });
      try {
        await installer.prepare('0.31.0', packageFile('0.31.0'), null);
        await installer.activate('0.31.0');
      } finally {
        chmodSync(stuck, 0o700);
      }
      expect(readlinkSync(join(releases, 'current'))).toBe(join(releases, '0.31.0'));
      expect(warned).toEqual(['Switched to the new release, but could not remove older ones']);
    }
  );

  it('never prunes a release outside the directory that current named', async () => {
    const releases = join(dir, 'releases');
    mkdirSync(releases);
    const baked = join(dir, 'opt', 'controller');
    mkdirSync(packageDir(baked), { recursive: true });
    symlinkSync(baked, join(releases, 'current'));
    const installer = new ReleasesDirInstaller({ npm: fakeNpm().setup, releasesDir: releases });
    await installer.prepare('0.31.0', packageFile('0.31.0'), null);
    await installer.activate('0.31.0');
    await installer.prepare('0.32.0', packageFile('0.32.0'), null);
    await installer.activate('0.32.0');
    expect(existsSync(baked)).toBe(true);
    expect(readdirSync(releases).sort()).toEqual(['0.31.0', '0.32.0', 'current']);
  });

  it('refuses a package that is not the version Switch named, leaving current as it was', async () => {
    const releases = join(dir, 'releases');
    mkdirSync(releases);
    const previous = installed(releases, '0.30.0', 10);
    symlinkSync(previous, join(releases, 'current'));
    const installer = new ReleasesDirInstaller({
      npm: fakeNpm({ says: '0.29.0' }).setup,
      releasesDir: releases,
    });
    await expect(installer.prepare('0.31.0', packageFile('0.31.0'), null)).rejects.toThrow(
      /says it is 0.29.0, not 0.31.0/
    );
    expect(readdirSync(releases).sort()).toEqual(['0.30.0', 'current']);
    expect(readlinkSync(join(releases, 'current'))).toBe(previous);
  });

  it('replaces a release of the same version installed before', async () => {
    const releases = join(dir, 'releases');
    mkdirSync(releases);
    const earlier = installed(releases, '0.31.0', 10);
    writeFileSync(join(earlier, 'stale'), '');
    const installer = new ReleasesDirInstaller({ npm: fakeNpm().setup, releasesDir: releases });
    await installer.prepare('0.31.0', packageFile('0.31.0'), null);
    await installer.activate('0.31.0');
    expect(existsSync(join(earlier, 'stale'))).toBe(false);
    expect(readdirSync(releases).sort()).toEqual(['0.31.0', 'current']);
  });
});

describe('PrefixInstaller', () => {
  it('installs over the prefix the controller came from, then checks the CLI there', async () => {
    const prefix = join(dir, 'local');
    const cli = join(packageDir(prefix), 'cli.mjs');
    const npm = fakeNpm();
    const installer = new PrefixInstaller({ npm: npm.setup, prefix, cli });
    await installer.prepare();
    expect(npm.calls).toEqual([]);
    await installer.activate('0.31.0', packageFile('0.31.0'));
    expect(npm.calls.map((call) => call.slice(1))).toEqual([
      [
        'install',
        '--global',
        '--ignore-scripts',
        '--prefix',
        prefix,
        join(dir, 'package-0.31.0.tgz'),
      ],
      [cli, '--version'],
    ]);
  });
});

/** An installer that records what it was asked, and fails where told. */
function recordingInstaller(fail: { prepare?: string; activate?: string } = {}) {
  const calls: string[] = [];
  const installer: ReleaseInstaller = {
    unavailable: null,
    prepare: async (version) => {
      calls.push(`prepare ${version}`);
      if (fail.prepare) throw new Error(fail.prepare);
    },
    activate: async (version) => {
      calls.push(`activate ${version}`);
      if (fail.activate) throw new Error(fail.activate);
    },
  };
  return { installer, calls };
}

function updater(
  overrides: Partial<ConstructorParameters<typeof SelfUpdater>[0]> & {
    installer: ReleaseInstaller;
  }
) {
  let saved: UpdateAttempt | null = null;
  const downloads: string[] = [];
  const clock = { now: 1_000_000 };
  const self = new SelfUpdater({
    version: '0.30.0',
    download: async (release) => {
      downloads.push(release.version);
      const file = join(dir, `download-${release.version}.tgz`);
      writeFileSync(file, '');
      return file;
    },
    attempts: { last: () => saved, save: (attempt) => void (saved = attempt) },
    guard: null,
    supervised: true,
    log: silentLogger,
    now: () => clock.now,
    ...overrides,
  });
  return { self, downloads, clock, attempt: () => saved };
}

function host(idle: boolean | boolean[] = true) {
  const answers = Array.isArray(idle) ? [...idle] : null;
  let restarts = 0;
  const stop = new AbortController();
  const lent: UpdateHost = {
    idle: async () => (answers ? (answers.shift() ?? true) : (idle as boolean)),
    restart: () => void restarts++,
    signal: stop.signal,
  };
  return { lent, restarts: () => restarts, stop };
}

const named = {
  version: '0.31.0',
  url: 'https://example.invalid/switch-agent-controller-0.31.0.tgz',
  sha256: SHA,
};

describe('SelfUpdater', () => {
  it('leaves a controller alone when Switch names no release, or the one it runs', async () => {
    const { installer, calls } = recordingInstaller();
    const { self, downloads } = updater({ installer });
    const idle = host();
    await self.offer(undefined, idle.lent);
    await self.offer(null, idle.lent);
    await self.offer({ ...named, version: '0.30.0' }, idle.lent);
    await self.offer({ broken: true }, idle.lent);
    expect(downloads).toEqual([]);
    expect(calls).toEqual([]);
    expect(self.status()).toBeNull();
    expect(idle.restarts()).toBe(0);
  });

  it('installs a newer version while idle, and restarts into it', async () => {
    const { installer, calls } = recordingInstaller();
    const { self, downloads } = updater({ installer });
    const idle = host();
    await self.offer(named, idle.lent);
    expect(downloads).toEqual(['0.31.0']);
    expect(calls).toEqual(['prepare 0.31.0', 'activate 0.31.0']);
    expect(idle.restarts()).toBe(1);
    expect(self.status()).toBeNull();
    expect(existsSync(join(dir, 'download-0.31.0.tgz'))).toBe(false);
  });

  it('refuses an older version, saying why, and downloads nothing', async () => {
    const { installer, calls } = recordingInstaller();
    const { self, downloads, attempt } = updater({ installer });
    const idle = host();
    await self.offer({ ...named, version: '0.29.0' }, idle.lent);
    expect(downloads).toEqual([]);
    expect(calls).toEqual([]);
    expect(attempt()).toBeNull();
    expect(idle.restarts()).toBe(0);
    expect(self.status()).toEqual({
      target: '0.29.0',
      state: 'failed',
      problem: expect.stringContaining('older than the 0.30.0 this controller runs'),
    });
  });

  it('follows only releases on its own line, saying why it refuses one on the other', async () => {
    const { installer } = recordingInstaller();
    const released = updater({ installer, version: '0.31.0' });
    await released.self.offer({ ...named, version: '0.31.1-dev.3.gabc1234' }, host().lent);
    expect(released.downloads).toEqual([]);
    expect(released.self.status()).toEqual({
      target: '0.31.1-dev.3.gabc1234',
      state: 'failed',
      problem: expect.stringContaining('follows only stable releases'),
    });

    // The exact case: semver ranks 0.33.4 above this dev build, which is newer code.
    const dev = updater({ installer, version: '0.33.4-dev.997.g84b768d' });
    await dev.self.offer({ ...named, version: '0.33.4' }, host().lent);
    expect(dev.downloads).toEqual([]);
    expect(dev.attempt()).toBeNull();
    expect(dev.self.status()).toMatchObject({
      state: 'failed',
      problem: expect.stringContaining('follows only development builds'),
    });
    await dev.self.offer({ ...named, version: '0.33.4-dev.3.gabc1234' }, host().lent);
    expect(dev.downloads).toEqual([]);
    await dev.self.offer({ ...named, version: '0.33.4-dev.998.gd043cf2' }, host().lent);
    expect(dev.downloads).toEqual(['0.33.4-dev.998.gd043cf2']);
  });

  it('follows one canary build to the next', async () => {
    const { installer, calls } = recordingInstaller();
    const canary = updater({ installer, version: '0.32.0-canary.9' });
    await canary.self.offer({ ...named, version: '0.32.0-canary.10' }, host().lent);
    expect(canary.downloads).toEqual(['0.32.0-canary.10']);
    expect(calls).toEqual(['prepare 0.32.0-canary.10', 'activate 0.32.0-canary.10']);
    expect(canary.self.status()).toBeNull();
  });

  it('refuses to rank against a version of its own it cannot read, saying so rather than calling the release older', async () => {
    const { installer, calls } = recordingInstaller();
    const { self, downloads, attempt } = updater({ installer, version: '0.30.0+local.1' });
    const idle = host();
    await self.offer(named, idle.lent);
    expect(downloads).toEqual([]);
    expect(calls).toEqual([]);
    expect(attempt()).toBeNull();
    expect(idle.restarts()).toBe(0);
    const report = self.status();
    expect(report).toMatchObject({ target: '0.31.0', state: 'failed' });
    expect(report!.problem).toContain(
      "This controller's own version, '0.30.0+local.1', cannot be compared with 0.31.0"
    );
    expect(report!.problem).not.toContain('older');
  });

  it('waits while a session runs, and goes ahead at a later report once none does', async () => {
    const { installer, calls } = recordingInstaller();
    const { self, downloads, attempt } = updater({ installer });
    const busy = host(false);
    await self.offer(named, busy.lent);
    expect(downloads).toEqual([]);
    expect(self.status()).toEqual({ target: '0.31.0', state: 'waiting_idle' });
    expect(attempt()).toBeNull();
    const idle = host();
    await self.offer(named, idle.lent);
    expect(calls).toEqual(['prepare 0.31.0', 'activate 0.31.0']);
    expect(idle.restarts()).toBe(1);
  });

  it('checks again right before switching, and waits when a session started meanwhile', async () => {
    const { installer, calls } = recordingInstaller();
    const { self, attempt } = updater({ installer });
    const started = host([true, false]);
    await self.offer(named, started.lent);
    expect(calls).toEqual(['prepare 0.31.0']);
    expect(started.restarts()).toBe(0);
    expect(self.status()).toEqual({ target: '0.31.0', state: 'waiting_idle' });
    expect(attempt()).toBeNull();
  });

  it('reports a failure, and does not try the same release again within the hour', async () => {
    const { installer, calls } = recordingInstaller({ prepare: 'npm install failed: EACCES' });
    const { self, clock, downloads } = updater({ installer });
    const idle = host();
    await self.offer(named, idle.lent);
    expect(self.status()).toEqual({
      target: '0.31.0',
      state: 'failed',
      problem: 'npm install failed: EACCES',
    });
    clock.now += RETRY_AFTER_MS - 1;
    await self.offer(named, idle.lent);
    expect(downloads).toEqual(['0.31.0']);
    clock.now += 1;
    await self.offer(named, idle.lent);
    expect(downloads).toEqual(['0.31.0', '0.31.0']);
    expect(calls).toEqual(['prepare 0.31.0', 'prepare 0.31.0']);
    expect(idle.restarts()).toBe(0);
  });

  it('tries a corrected package under the same version at once, and holds the same one', async () => {
    const { installer } = recordingInstaller({ prepare: 'SHA-256 mismatch' });
    const { self, downloads } = updater({ installer });
    const idle = host();
    await self.offer(named, idle.lent);
    await self.offer(named, idle.lent);
    expect(downloads).toEqual(['0.31.0']);
    await self.offer({ ...named, sha256: 'b'.repeat(64) }, idle.lent);
    expect(downloads).toEqual(['0.31.0', '0.31.0']);
  });

  it('holds a release that did not start for a day, saying why', async () => {
    const { installer } = recordingInstaller();
    const { self, downloads, clock } = updater({
      installer,
      attempts: {
        last: () => ({
          target: '0.31.0',
          sha256: SHA,
          at: 1_000_000,
          problem:
            '0.31.0 was installed but did not start (exit code 2). This device went back to 0.30.0.',
          hold: 'day',
        }),
        save: () => {},
      },
    });
    const idle = host();
    clock.now = 1_000_000 + START_FAILURE_HOLD_MS - 1;
    await self.offer(named, idle.lent);
    expect(downloads).toEqual([]);
    expect(self.status()).toEqual({
      target: '0.31.0',
      state: 'failed',
      problem: expect.stringContaining('did not start (exit code 2)'),
    });
    clock.now += 1;
    await self.offer(named, idle.lent);
    expect(downloads).toEqual(['0.31.0']);
  });

  it('arms the start guard after installing and before switching, and switches nothing when it cannot', async () => {
    // The guard writes into the installer's own call log, so the order is the order they ran in.
    const guard = (log: string[], arm: () => Promise<boolean>): StartGuard => ({
      arm: async () => {
        log.push('arm');
        return arm();
      },
      disarm: async () => void log.push('disarm'),
    });
    const ok = recordingInstaller();
    const armed = updater({ installer: ok.installer, guard: guard(ok.calls, async () => true) });
    await armed.self.offer(named, host().lent);
    expect(ok.calls).toEqual(['prepare 0.31.0', 'arm', 'activate 0.31.0']);

    const refused = recordingInstaller();
    const broken = updater({
      installer: refused.installer,
      guard: guard(refused.calls, async () => {
        throw new Error('systemctl enable failed');
      }),
    });
    const idle = host();
    await broken.self.offer(named, idle.lent);
    expect(refused.calls).toEqual(['prepare 0.31.0', 'arm']);
    expect(idle.restarts()).toBe(0);
    expect(broken.self.status()).toMatchObject({
      state: 'failed',
      problem: expect.stringContaining('Could not arm the start guard'),
    });

    const failing = recordingInstaller({ activate: 'rename failed' });
    const undone = updater({
      installer: failing.installer,
      guard: guard(failing.calls, async () => true),
    });
    await undone.self.offer(named, host().lent);
    expect(failing.calls).toEqual(['prepare 0.31.0', 'arm', 'activate 0.31.0', 'disarm']);
  });

  it('tries a release Switch names next at once, whatever failed before', async () => {
    const failing = recordingInstaller({ activate: 'broken' });
    const { self, downloads } = updater({ installer: failing.installer });
    const idle = host();
    await self.offer(named, idle.lent);
    await self.offer({ ...named, version: '0.32.0' }, idle.lent);
    expect(downloads).toEqual(['0.31.0', '0.32.0']);
  });

  it('reports a restart that came back on the old version rather than looping', async () => {
    const { installer } = recordingInstaller();
    const first = updater({ installer });
    await first.self.offer(named, host().lent);
    // The service started it again, still on 0.30.0, with the attempt kept in the store.
    const saved = first.attempt();
    const again = updater({
      installer,
      attempts: { last: () => saved, save: () => {} },
      now: () => first.clock.now + 60_000,
    });
    const idle = host();
    await again.self.offer(named, idle.lent);
    expect(again.downloads).toEqual([]);
    expect(again.self.status()).toMatchObject({ target: '0.31.0', state: 'failed' });
    expect(idle.restarts()).toBe(0);
  });

  it('says why when it cannot install a release itself', async () => {
    const { self, downloads } = updater({
      installer: unavailableInstaller('This controller runs from a checkout.'),
    });
    await self.offer(named, host().lent);
    expect(downloads).toEqual([]);
    expect(self.status()).toEqual({
      target: '0.31.0',
      state: 'failed',
      problem: 'This controller runs from a checkout.',
    });
  });

  it('with self-update turned off, installs nothing and says so', async () => {
    const { self, downloads } = updater({ installer: unavailableInstaller(SELF_UPDATE_OFF) });
    const idle = host();
    await self.offer(named, idle.lent);
    expect(downloads).toEqual([]);
    expect(idle.restarts()).toBe(0);
    expect(self.status()).toEqual({
      target: '0.31.0',
      state: 'failed',
      problem: expect.stringMatching(
        /Self-update is turned off .*SWITCH_CONTROLLER_SELF_UPDATE=off/
      ),
    });
  });

  it('reports a release whose signature does not verify as failed, and does not install it', async () => {
    const { installer, calls } = recordingInstaller();
    const { self } = updater({
      installer,
      download: async () => {
        throw new Error('The release signature does not verify switch-agent-controller 0.31.0.');
      },
    });
    const idle = host();
    await self.offer(named, idle.lent);
    expect(calls).toEqual([]);
    expect(idle.restarts()).toBe(0);
    expect(self.status()).toEqual({
      target: '0.31.0',
      state: 'failed',
      problem: 'The release signature does not verify switch-agent-controller 0.31.0.',
    });
  });

  it('outside a service, installs and says a restart is needed rather than exiting', async () => {
    const { installer, calls } = recordingInstaller();
    const { self } = updater({ installer, supervised: false });
    const idle = host();
    await self.offer(named, idle.lent);
    expect(calls).toEqual(['prepare 0.31.0', 'activate 0.31.0']);
    expect(idle.restarts()).toBe(0);
    expect(self.status()).toMatchObject({ target: '0.31.0', state: 'restart_needed' });
    await self.offer(named, idle.lent);
    expect(calls).toHaveLength(2);
  });

  it('stops short of switching when the controller is stopping', async () => {
    const { installer, calls } = recordingInstaller();
    const { self, attempt } = updater({ installer });
    const stopping = host();
    const offered = self.offer(named, stopping.lent);
    stopping.stop.abort();
    await offered;
    expect(calls).not.toContain('activate 0.31.0');
    expect(stopping.restarts()).toBe(0);
    expect(attempt()).toBeNull();
  });
});
