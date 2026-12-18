import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import { EXIT_RESTARTING } from './exit-codes';
import { defaultDataDir } from './paths';
import {
  LAUNCHD_FINAL_EXIT_CODES,
  launchdPlist,
  serviceIdentity,
  systemdUnit,
  type ServiceSpec,
  uninstallService,
} from './service';

const SPEC: ServiceSpec = {
  node: '/usr/bin/node',
  cli: '/home/me/.local/lib/node_modules/switch-agent-controller/cli.mjs',
  dataDir: '/srv/controller data',
  workspace: null,
  envFile: '/home/me/agents.env',
  sharedHostBundle: null,
  releasesDir: null,
  path: '/home/me/.local/bin:/usr/bin:/bin',
};

describe('systemdUnit', () => {
  it('runs the controller on its data directory, restarting on exit code 1 only', () => {
    const unit = systemdUnit(SPEC);
    expect(unit).toContain(
      'ExecStart="/usr/bin/node" "/home/me/.local/lib/node_modules/switch-agent-controller/cli.mjs" "run" "--data-dir" "/srv/controller data" "--env-file" "/home/me/agents.env"'
    );
    expect(unit).toContain('Environment="PATH=/home/me/.local/bin:/usr/bin:/bin"');
    expect(unit).toContain('Restart=on-failure');
    expect(unit).toContain('RestartPreventExitStatus=2 3 4 5 6');
    expect(unit).not.toContain('--launchd');
  });

  it('names a controller of a workspace by its data directory and workspace', () => {
    const unit = systemdUnit({
      ...SPEC,
      dataDir: '/srv/controller data/workspace-controllers/switch.example.com/workspace-ws-1',
      workspace: { dataDir: '/srv/controller data', argument: 'switch.example.com/ws-1' },
    });
    expect(unit).toContain(
      '"run" "--data-dir" "/srv/controller data" "--workspace" "switch.example.com/ws-1" "--env-file"'
    );
  });

  it('runs through the releases directory, and tells the controller where it is', () => {
    const unit = systemdUnit({
      ...SPEC,
      cli: '/srv/controller data/releases/current/lib/node_modules/switch-agent-controller/cli.mjs',
      releasesDir: '/srv/controller data/releases',
    });
    expect(unit).toContain(
      '"/srv/controller data/releases/current/lib/node_modules/switch-agent-controller/cli.mjs" "run" "--data-dir" "/srv/controller data" "--env-file" "/home/me/agents.env" "--releases-dir" "/srv/controller data/releases"'
    );
  });

  it('escapes systemd specifiers and variables and refuses a newline', () => {
    const unit = systemdUnit({
      ...SPEC,
      dataDir: '/srv/100%h $HOME',
      path: '/opt/50%u/bin:/usr/bin',
    });
    expect(unit).toContain('"--data-dir" "/srv/100%%h $$HOME"');
    expect(unit).toContain('Environment="PATH=/opt/50%%u/bin:/usr/bin"');
    expect(() => systemdUnit({ ...SPEC, path: '/usr/bin\nExecStartPre=/bin/sh' })).toThrow(
      /control characters/
    );
  });

  it('restarts on 7, restarting into an update', () => {
    const prevented = systemdUnit(SPEC)
      .split('\n')
      .find((line) => line.startsWith('RestartPreventExitStatus='))!;
    expect(prevented.split('=')[1]!.split(' ')).not.toContain(String(EXIT_RESTARTING));
  });

  it('escapes specifiers and refuses a newline, so no directive can be injected', () => {
    const spec: ServiceSpec = {
      ...SPEC,
      sharedHostBundle: '/srv/bundle%n',
      releasesDir: '/srv/releases%i',
    };
    const unit = systemdUnit(spec);
    expect(unit).toContain('bundle%%n');
    expect(unit).toContain('releases%%i');
    expect(() =>
      systemdUnit({
        ...spec,
        dataDir: '/srv/dir%u\nExecStartPre=/bin/evil\r\n',
      })
    ).toThrow(/control characters/);
    expect(() =>
      systemdUnit({
        ...spec,
        path: '/usr/bin\nExecStartPre=/bin/sh -c "touch /tmp/pwned"',
      })
    ).toThrow(/control characters/);
  });
});

describe('launchdPlist', () => {
  it('runs with --launchd, restarts only an unsuccessful exit, and logs to a file', () => {
    const plist = launchdPlist(
      { ...SPEC, dataDir: '/Users/me/A & B' },
      'com.switch.agent-controller',
      '/Users/me/A & B/controller.log'
    );
    expect(plist).toContain('<string>/Users/me/A &amp; B</string>');
    expect(plist).toContain('<string>--launchd</string>');
    expect(plist).toMatch(/<key>SuccessfulExit<\/key>\s*<false\/>/);
    // 7 stays 7 under --launchd, so KeepAlive starts it again on its new release.
    expect(LAUNCHD_FINAL_EXIT_CODES).not.toContain(EXIT_RESTARTING);
    expect(plist).toContain(
      '<key>StandardErrorPath</key>\n  <string>/Users/me/A &amp; B/controller.log</string>'
    );
  });
});

describe('serviceIdentity', () => {
  it('names the default data directory plainly, and any other with a hash of its path', () => {
    const home = defaultDataDir({
      platform: process.platform,
      env: process.env,
      home: homedir(),
    });
    expect(serviceIdentity(home)).toEqual({
      unit: 'switch-agent-controller',
      label: 'com.switch.agent-controller',
    });
    const other = serviceIdentity('/srv/controller');
    expect(other.unit).toMatch(/^switch-agent-controller-[0-9a-f]{8}$/);
    expect(other.label).toMatch(/^com\.switch\.agent-controller\.[0-9a-f]{8}$/);
    expect(serviceIdentity('/srv/other').unit).not.toBe(other.unit);
  });

  it('names a data folder as Switch Console works it out after enroll (shared vectors)', () => {
    const { vectors } = JSON.parse(
      readFileSync(new URL('./testing/service-unit-vectors.json', import.meta.url), 'utf8')
    ) as { vectors: { dataDir: string; unit: string }[] };
    for (const vector of vectors) expect(serviceIdentity(vector.dataDir).unit).toBe(vector.unit);
  });
});

describe.skipIf(process.platform !== 'linux')('uninstallService', () => {
  it('stops and removes a start guard unit left beside the service, before the service', async () => {
    const config = mkdtempSync(join(tmpdir(), 'uninstall-'));
    vi.stubEnv('XDG_CONFIG_HOME', config);
    try {
      const dataDir = join(config, 'data');
      const unit = serviceIdentity(dataDir).unit;
      const units = join(config, 'systemd', 'user');
      mkdirSync(units, { recursive: true });
      writeFileSync(join(units, `${unit}.service`), '');
      writeFileSync(join(units, `${unit}-start-guard.service`), '');
      const calls: string[] = [];
      await uninstallService(dataDir, async (_file, args) => {
        calls.push(args.join(' '));
        return { stdout: 'active' };
      });
      expect(calls.filter((call) => call.includes('disable'))).toEqual([
        `--user disable --now ${unit}-start-guard.service`,
        `--user disable --now ${unit}`,
      ]);
      expect(existsSync(join(units, `${unit}-start-guard.service`))).toBe(false);
      expect(existsSync(join(units, `${unit}.service`))).toBe(false);
    } finally {
      vi.unstubAllEnvs();
      rmSync(config, { recursive: true, force: true });
    }
  });
});
