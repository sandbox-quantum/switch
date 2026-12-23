import { mkdirSync, mkdtempSync, rmSync, statSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import {
  readDevicePolicy,
  SDK_SESSIONS_DIR_ENV,
  sealingKeyFingerprint,
} from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EXIT_CONFIGURATION, EXIT_FAILURE, EXIT_OK } from './exit-codes';
import { createLogger } from './log';
import {
  announceUpdate,
  boxModeFrom,
  infoChange,
  installerFor,
  isSupervised,
  main,
  planServiceReleases,
  updateCommand,
} from './main';
import { dataLayout, defaultDataDir } from './paths';
import { CONTROLLER_CREDENTIAL, FileSecretStore } from './secrets';
import { ReleasesDirInstaller } from './self-update';
import { ControllerStore } from './store';

let dir: string;
let bundle: string;
let stderr: string[];

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'controller-main-'));
  bundle = join(dir, 'shared-host.mjs');
  writeFileSync(bundle, '');
  stderr = [];
  vi.spyOn(process.stderr, 'write').mockImplementation((chunk) => {
    stderr.push(String(chunk));
    return true;
  });
  vi.spyOn(process.stdout, 'write').mockImplementation(() => true);
  // `run` unrefs its IPC channel so a parent's channel never keeps a controller
  // alive. Here that channel is the test worker's own link to vitest: unrefed,
  // the worker can exit mid-file whenever nothing else holds its event loop.
  if (process.channel) vi.spyOn(process.channel, 'unref').mockImplementation(() => {});
});

afterEach(() => {
  // Here too, not only in each test: a test whose `main` throws never reaches its own.
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  delete process.env[SDK_SESSIONS_DIR_ENV];
  rmSync(dir, { recursive: true, force: true });
});

/** Switch's answer to a token exchange by the controller from before, naming its workspace. */
function rootToken(id: string, name: string): object {
  return {
    access_token: 'swct_test',
    expires_at: new Date(Date.now() + 3_600_000).toISOString(),
    workspace: { id, name },
  };
}

/** The last line the CLI wrote to stderr: the reason a parent shows. */
function lastLine(): string {
  return stderr.join('').trimEnd().split('\n').at(-1) ?? '';
}

describe('main', () => {
  it('exits 2 for arguments it cannot run with, and says why last', async () => {
    expect(await main(['launch'])).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toBe("switch-agent-controller: Unknown command 'launch'.");
    expect(await main(['run', '--no-such-flag'])).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toMatch(/^switch-agent-controller: Unknown option '--no-such-flag'/);
    expect(await main(['run', '--controller-id', 'controller-1'])).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toBe(
      'switch-agent-controller: --controller-id and --server adopt an identity together; pass both.'
    );
    expect(await main(['run', '--updated-by-console', '--releases-dir', '/tmp/releases'])).toBe(
      EXIT_CONFIGURATION
    );
    expect(lastLine()).toMatch(/--updated-by-console and --releases-dir disagree/);
    expect(await main(['enroll', '--server', 'https://switch.example.com'])).toBe(
      EXIT_CONFIGURATION
    );
    expect(await main([])).toBe(EXIT_CONFIGURATION);
    expect(await main(['--help'])).toBe(EXIT_OK);
    expect(await main(['--device-id'])).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toBe('switch-agent-controller: --device-id needs --device-root.');
  });

  it('allows an agent bypass or a directory on this device, and takes it back', async () => {
    const data = join(dir, 'data');
    expect(await main(['allow', 'agent-1', '--data-dir', data])).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toMatch(/allow needs --bypass, --directory <dir>, or both/);
    expect(await main(['allow', '../agent', '--bypass', '--data-dir', data])).toBe(
      EXIT_CONFIGURATION
    );
    expect(
      await main(['allow', 'agent-1', '--bypass', '--directory', '/srv/repos', '--data-dir', data])
    ).toBe(EXIT_OK);
    expect(
      await main(['allow', '--every-agent', '--directory', '/srv/shared', '--data-dir', data])
    ).toBe(EXIT_OK);
    expect(await readDevicePolicy(data)).toEqual({
      version: 1,
      agents: {
        'agent-1': { bypass: true, directories: [resolve('/srv/repos')] },
        '*': { directories: [resolve('/srv/shared')] },
      },
    });
    expect(await main(['disallow', 'agent-1', '--bypass', '--data-dir', data])).toBe(EXIT_OK);
    expect((await readDevicePolicy(data)).agents['agent-1']).toEqual({
      directories: [resolve('/srv/repos')],
    });
    expect(await main(['disallow', 'agent-1', '--data-dir', data])).toBe(EXIT_OK);
    expect(await main(['policy', '--data-dir', data])).toBe(EXIT_OK);
    expect((await readDevicePolicy(data)).agents['agent-1']).toBeUndefined();
  });

  it('lands every one of several changes to what the device allows made at once', async () => {
    const data = join(dir, 'data');
    expect(await main(['allow', 'agent-1', '--bypass', '--data-dir', data])).toBe(EXIT_OK);
    expect(
      await Promise.all([
        main(['disallow', 'agent-1', '--bypass', '--data-dir', data]),
        main(['allow', 'agent-2', '--bypass', '--data-dir', data]),
        main(['allow', 'agent-3', '--directory', '/srv/repos', '--data-dir', data]),
      ])
    ).toEqual([EXIT_OK, EXIT_OK, EXIT_OK]);
    expect(await readDevicePolicy(data)).toEqual({
      version: 1,
      agents: {
        'agent-2': { bypass: true },
        'agent-3': { directories: [resolve('/srv/repos')] },
      },
    });
  });

  it.each([
    [400, 'enrollment_code_invalid', false, EXIT_CONFIGURATION],
    [410, 'enrollment_code_expired', false, EXIT_CONFIGURATION],
    [503, 'internal', true, EXIT_FAILURE],
  ])(
    'a refused enrolment (%i %s) exits so a retrying caller knows whether to try again',
    async (status, errorCode, retryable, exit) => {
      vi.stubGlobal(
        'fetch',
        vi.fn(
          async () =>
            new Response(
              JSON.stringify({ error: { code: errorCode, message: 'refused', retryable } }),
              { status, headers: { 'Content-Type': 'application/json' } }
            )
        )
      );
      const code = await main([
        'enroll',
        '--server',
        'https://switch.example.com',
        '--code',
        'swce_test',
        '--data-dir',
        dir,
        '--secret-store',
        'file',
      ]);
      expect(code).toBe(exit);
      expect(lastLine()).toBe(`switch-agent-controller: ${errorCode}: refused`);
    }
  );

  it('a network failure while enrolling exits 1, to be tried again', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('fetch failed');
      })
    );
    const code = await main([
      'enroll',
      '--server',
      'https://switch.example.com',
      '--code',
      'swce_test',
      '--data-dir',
      dir,
      '--secret-store',
      'file',
    ]);
    expect(code).toBe(EXIT_FAILURE);
  });

  it('enrolls with the name and description it is given', async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: string, init: RequestInit) => {
        bodies.push(JSON.parse(String(init.body)));
        return new Response(
          JSON.stringify({ controller_id: 'controller-1', credential: 'swcc_test' }),
          { status: 201, headers: { 'Content-Type': 'application/json' } }
        );
      })
    );
    const code = await main([
      'enroll',
      '--server',
      'https://switch.example.com',
      '--code',
      'swce_test',
      '--name',
      'build-box',
      '--description',
      '  The build box in the office ',
      '--data-dir',
      dir,
      '--secret-store',
      'file',
    ]);
    vi.unstubAllGlobals();
    expect(code).toBe(EXIT_OK);
    expect(bodies).toHaveLength(1);
    expect(bodies[0]).toMatchObject({
      controller: { kind: 'daemon', name: 'build-box', description: 'The build box in the office' },
    });
  });

  it('prints the key logins are sealed to, as enrolled, and nothing for a directory with none', async () => {
    const out = () =>
      vi
        .mocked(process.stdout.write)
        .mock.calls.map(([chunk]) => String(chunk))
        .join('');
    expect(await main(['sealing-key', '--data-dir', dir])).toBe(EXIT_OK);
    expect(JSON.parse(out())).toEqual({ publicKey: null, fingerprint: null });

    const bodies: { public_key: { key: string } }[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: string, init: RequestInit) => {
        bodies.push(JSON.parse(String(init.body)));
        return new Response(
          JSON.stringify({ controller_id: 'controller-1', credential: 'swcc_test' }),
          { status: 201, headers: { 'Content-Type': 'application/json' } }
        );
      })
    );
    const enrolled = await main([
      'enroll',
      '--server',
      'https://switch.example.com',
      '--code',
      'swce_test',
      '--data-dir',
      dir,
      '--secret-store',
      'file',
    ]);
    vi.unstubAllGlobals();
    expect(enrolled).toBe(EXIT_OK);
    const sent = bodies[0]!.public_key.key;
    expect(out()).toContain(`Login key: ${sealingKeyFingerprint(sent)}`);

    vi.mocked(process.stdout.write).mockClear();
    expect(await main(['sealing-key', '--data-dir', dir])).toBe(EXIT_OK);
    expect(JSON.parse(out())).toEqual({
      publicKey: sent,
      fingerprint: sealingKeyFingerprint(sent),
    });
    expect(out()).not.toContain('privateKey');
  });

  it.skipIf(process.platform === 'win32')(
    'keeps a controller from before in the data directory, and each further workspace beside it',
    async () => {
      vi.stubEnv('HOME', dir);
      vi.stubEnv('XDG_STATE_HOME', join(dir, 'state'));
      vi.stubEnv('SWITCH_CONTROLLER_DATA_DIR', '');
      const base = defaultDataDir({ platform: process.platform, env: process.env, home: dir });
      mkdirSync(base, { recursive: true });
      const before = ControllerStore.open(dataLayout(base).database);
      before.saveIdentity({
        controllerId: 'controller-a',
        server: 'https://switch.example.com',
        name: 'box',
        enrolledAt: '2026-01-01T00:00:00.000Z',
      });
      before.close();
      await new FileSecretStore(dataLayout(base).secrets).set(CONTROLLER_CREDENTIAL, 'swcc_root');
      const written: string[] = [];
      vi.mocked(process.stdout.write).mockImplementation((chunk) => {
        written.push(String(chunk));
        return true;
      });
      const deviceIds: unknown[] = [];
      const answers = [
        { controller_id: 'controller-b', workspace: { id: 'ws-b', name: 'Beta' } },
        { controller_id: 'controller-a', workspace: { id: 'ws-a', name: 'Alpha' }, adopted: true },
      ];
      vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string, init: RequestInit) => {
          if (url.endsWith('/token'))
            return new Response(JSON.stringify(rootToken('ws-a', 'Alpha')), { status: 200 });
          deviceIds.push(JSON.parse(String(init.body)).controller.device_id);
          return new Response(JSON.stringify({ credential: 'swcc_test', ...answers.shift() }), {
            status: 201,
            headers: { 'Content-Type': 'application/json' },
          });
        })
      );
      const enroll = () =>
        main([
          'enroll',
          '--server',
          'https://switch.example.com',
          '--code',
          'swce_test',
          '--secret-store',
          'file',
        ]);
      const dataLine = () => /^Data: (.*)$/m.exec(written.join(''))?.[1];

      expect(await enroll()).toBe(EXIT_OK);
      const second = join(base, 'workspace-controllers', 'switch.example.com', 'workspace-ws-b');
      expect(dataLine()).toBe(second);
      expect(written.join('')).toContain('Workspace: Beta');
      expect(written.join('')).toContain(
        `install-service --data-dir '${base}' --workspace 'switch.example.com/ws-b'`
      );

      // Enrolled again in the first workspace, Switch takes over the device it was there.
      written.length = 0;
      expect(await enroll()).toBe(EXIT_OK);
      expect(dataLine()).toBe(base);
      vi.unstubAllGlobals();
      expect(new Set(deviceIds).size).toBe(1);
      // It knows its workspace now, and its agents keep the folder they had.
      const root = ControllerStore.open(dataLayout(base).database);
      expect(root.workspace()).toEqual({ id: 'ws-a', name: 'Alpha' });
      expect(root.agentsWorkspace()).toBeNull();
      root.close();
      const beside = ControllerStore.open(dataLayout(second).database);
      expect(beside.agentsWorkspace()).toBe('ws-b');
      beside.close();

      // Without --workspace, the controller from before, in the root; its service names the root too.
      expect(await main(['sealing-key'])).toBe(EXIT_OK);
      expect(await main(['sealing-key', '--data-dir', base])).toBe(EXIT_OK);
      expect(await main(['sealing-key', '--workspace', 'beta'])).toBe(EXIT_OK);
      expect(await main(['sealing-key', '--workspace', 'switch.example.com/ws-b'])).toBe(EXIT_OK);
      expect(await main(['sealing-key', '--workspace', 'gamma'])).toBe(EXIT_CONFIGURATION);
    }
  );

  it.skipIf(process.platform === 'win32')(
    'refuses a controller from before that Switch did not take over, and one whose Switch does not name its workspace',
    async () => {
      vi.stubEnv('SWITCH_CONTROLLER_DATA_DIR', '');
      const store = ControllerStore.open(dataLayout(dir).database);
      store.saveIdentity({
        controllerId: 'controller-a',
        server: 'https://switch.example.com',
        name: 'box',
        enrolledAt: '2026-01-01T00:00:00.000Z',
      });
      store.close();
      await new FileSecretStore(dataLayout(dir).secrets).set(CONTROLLER_CREDENTIAL, 'swcc_root');
      const enrolls: string[] = [];
      let token: object = rootToken('ws-a', 'Alpha');
      vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string) => {
          if (url.endsWith('/token')) return new Response(JSON.stringify(token), { status: 200 });
          enrolls.push(url);
          // Still connected, so Switch adds another controller in the same workspace.
          return new Response(
            JSON.stringify({
              controller_id: 'controller-a2',
              credential: 'swcc_new',
              workspace: { id: 'ws-a', name: 'Alpha' },
            }),
            { status: 201 }
          );
        })
      );
      const enroll = () =>
        main([
          'enroll',
          '--server',
          'https://switch.example.com',
          '--code',
          'swce_test',
          '--data-dir',
          dir,
          '--secret-store',
          'file',
        ]);

      expect(await enroll()).toBe(EXIT_CONFIGURATION);
      expect(lastLine()).toMatch(/already holds controller controller-a .*still connected/);
      const kept = ControllerStore.open(dataLayout(dir).database);
      expect(kept.identity()?.controllerId).toBe('controller-a');
      // It learnt its workspace, and its agents keep the folder they had.
      expect(kept.workspace()).toEqual({ id: 'ws-a', name: 'Alpha' });
      expect(kept.agentsWorkspace()).toBeNull();
      kept.saveWorkspace(null, false);
      kept.close();
      expect(await new FileSecretStore(dataLayout(dir).secrets).get(CONTROLLER_CREDENTIAL)).toBe(
        'swcc_root'
      );

      // A Switch from before does not say, and the code is never spent.
      enrolls.length = 0;
      token = { access_token: 'swct_test', expires_at: '2026-01-01T01:00:00Z' };
      expect(await enroll()).toBe(EXIT_CONFIGURATION);
      expect(lastLine()).toMatch(/does not say which workspace/);
      expect(enrolls).toEqual([]);
    }
  );

  it.skipIf(process.platform === 'win32')(
    'enrolls in place of a controller from before that was deleted in Switch',
    async () => {
      vi.stubEnv('SWITCH_CONTROLLER_DATA_DIR', '');
      const store = ControllerStore.open(dataLayout(dir).database);
      store.saveIdentity({
        controllerId: 'controller-a',
        server: 'https://switch.example.com',
        name: 'box',
        enrolledAt: '2026-01-01T00:00:00.000Z',
      });
      store.close();
      await new FileSecretStore(dataLayout(dir).secrets).set(CONTROLLER_CREDENTIAL, 'swcc_root');
      vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string) =>
          url.endsWith('/token')
            ? new Response(
                JSON.stringify({
                  error: {
                    code: 'invalid_credential',
                    message: 'The credential is not valid.',
                    retryable: false,
                  },
                }),
                { status: 401 }
              )
            : new Response(
                JSON.stringify({
                  controller_id: 'controller-b',
                  credential: 'swcc_new',
                  workspace: { id: 'ws-b', name: 'Beta' },
                }),
                { status: 201 }
              )
        )
      );
      expect(
        await main([
          'enroll',
          '--server',
          'https://switch.example.com',
          '--code',
          'swce_test',
          '--data-dir',
          dir,
          '--secret-store',
          'file',
        ])
      ).toBe(EXIT_OK);
      const replaced = ControllerStore.open(dataLayout(dir).database);
      expect(replaced.identity()?.controllerId).toBe('controller-b');
      replaced.close();
    }
  );

  it('enrolls a fresh data directory in a folder per workspace', async () => {
    const written: string[] = [];
    vi.mocked(process.stdout.write).mockImplementation((chunk) => {
      written.push(String(chunk));
      return true;
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              controller_id: 'controller-1',
              credential: 'swcc_test',
              workspace: { id: 'ws-1', name: 'One' },
            }),
            { status: 201, headers: { 'Content-Type': 'application/json' } }
          )
      )
    );
    expect(
      await main([
        'enroll',
        '--server',
        'https://switch.example.com',
        '--code',
        'swce_test',
        '--data-dir',
        dir,
        '--secret-store',
        'file',
      ])
    ).toBe(EXIT_OK);
    vi.unstubAllGlobals();
    expect(/^Data: (.*)$/m.exec(written.join(''))?.[1]).toBe(
      join(resolve(dir), 'workspace-controllers', 'switch.example.com', 'workspace-ws-1')
    );
    expect(await main(['sealing-key', '--data-dir', dir])).toBe(EXIT_OK);
  });

  it('says which controller it is when it took over the one this machine was', async () => {
    const written: string[] = [];
    vi.mocked(process.stdout.write).mockImplementation((chunk) => {
      written.push(String(chunk));
      return true;
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              controller_id: 'controller-0',
              credential: 'swcc_test',
              adopted: true,
            }),
            { status: 201, headers: { 'Content-Type': 'application/json' } }
          )
      )
    );
    const code = await main([
      'enroll',
      '--server',
      'https://switch.example.com',
      '--code',
      'swce_test',
      '--name',
      'build-box',
      '--data-dir',
      dir,
      '--secret-store',
      'file',
    ]);
    vi.unstubAllGlobals();
    expect(code).toBe(EXIT_OK);
    const out = written.join('');
    expect(out).toContain('which this machine was before; its agents stay on it.');
    // Switch Console reads the id off this line when it sets up an SSH host.
    expect(/Enrolled as controller (\S+)/.exec(out)?.[1]).toBe('controller-0');
  });

  it('enrolls without a description when none is given, and refuses an overlong one', async () => {
    const bodies: Record<string, unknown>[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: string, init: RequestInit) => {
        bodies.push(JSON.parse(String(init.body)));
        return new Response(
          JSON.stringify({ controller_id: 'controller-1', credential: 'swcc_test' }),
          { status: 201, headers: { 'Content-Type': 'application/json' } }
        );
      })
    );
    const base = [
      'enroll',
      '--server',
      'https://switch.example.com',
      '--code',
      'swce_test',
      '--secret-store',
      'file',
    ];
    expect(await main([...base, '--description', 'x'.repeat(501), '--data-dir', dir])).toBe(
      EXIT_CONFIGURATION
    );
    expect(lastLine()).toBe(
      'switch-agent-controller: --description must be at most 500 characters.'
    );
    expect(await main([...base, '--name', 'box', '--data-dir', dir])).toBe(EXIT_OK);
    vi.unstubAllGlobals();
    expect(bodies).toHaveLength(1);
    expect(bodies[0]!.controller).not.toHaveProperty('description');
  });

  it('exits 2 when the data directory belongs to another controller', async () => {
    const store = ControllerStore.open(join(dir, 'controller.db'));
    store.saveIdentity({
      controllerId: 'controller-1',
      server: 'https://switch.example.com',
      name: 'box',
      enrolledAt: '2026-01-01T00:00:00.000Z',
    });
    store.close();
    const code = await main([
      'run',
      '--data-dir',
      dir,
      '--controller-id',
      'controller-2',
      '--server',
      'https://switch.example.com',
      '--shared-host-bundle',
      bundle,
    ]);
    expect(code).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toMatch(/already belongs to controller controller-1/);
  });

  it('exits 2 when the shared host bundle is missing, or the server URL is not one', async () => {
    expect(
      await main(['run', '--data-dir', dir, '--shared-host-bundle', join(dir, 'missing.mjs')])
    ).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toMatch(/shared host bundle .*missing\.mjs does not exist/);
    expect(
      await main([
        'run',
        '--data-dir',
        dir,
        '--controller-id',
        'controller-1',
        '--server',
        'http://switch.example.com',
        '--shared-host-bundle',
        bundle,
      ])
    ).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toMatch(/must use https/);
  });

  it("set-info changes the machine's name and description, and records the name", async () => {
    const store = ControllerStore.open(join(dir, 'controller.db'));
    store.saveIdentity({
      controllerId: 'controller-1',
      server: 'https://switch.example.com',
      name: 'box',
      enrolledAt: '2026-01-01T00:00:00.000Z',
    });
    store.close();
    await new FileSecretStore(dataLayout(dir).secrets).set(CONTROLLER_CREDENTIAL, 'swcc_test');
    const calls: { method: string; url: string; body: unknown; auth: string | null }[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init: RequestInit) => {
        const headers = new Headers(init.headers);
        calls.push({
          method: String(init.method),
          url,
          body: init.body ? JSON.parse(String(init.body)) : null,
          auth: headers.get('Authorization'),
        });
        const body = url.endsWith('/token')
          ? {
              access_token: 'swct_test',
              expires_at: new Date(Date.now() + 3_600_000).toISOString(),
            }
          : { id: 'controller-1', name: 'build-box', description: null, state: 'online' };
        return new Response(JSON.stringify(body), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      })
    );
    const code = await main([
      'set-info',
      '--name',
      ' build-box ',
      '--description',
      '',
      '--data-dir',
      dir,
    ]);
    vi.unstubAllGlobals();
    expect(code).toBe(EXIT_OK);
    expect(calls.map((c) => [c.method, c.url])).toEqual([
      ['POST', 'https://switch.example.com/v1/management/controllers/controller-1/token'],
      ['PATCH', 'https://switch.example.com/v1/management/controllers/controller-1'],
    ]);
    expect(calls[0]!.body).toEqual({ credential: 'swcc_test' });
    expect(calls[1]!.body).toEqual({ name: 'build-box', description: null });
    expect(calls[1]!.auth).toBe('Bearer swct_test');
    const reopened = ControllerStore.open(join(dir, 'controller.db'));
    expect(reopened.identity()?.name).toBe('build-box');
    reopened.close();
  });

  it('set-info refuses what it cannot send, before calling Switch', async () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal('fetch', fetchSpy);
    expect(await main(['set-info', '--data-dir', dir])).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toBe(
      'switch-agent-controller: set-info needs --name, --description, or both.'
    );
    expect(await main(['set-info', '--name', '  ', '--data-dir', dir])).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toBe('switch-agent-controller: --name must not be blank.');
    expect(await main(['set-info', '--name', 'box', '--data-dir', dir])).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toMatch(/holds no enrolled controller/);
    vi.unstubAllGlobals();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('set-info exits 1 when Switch refuses the change', async () => {
    const store = ControllerStore.open(join(dir, 'controller.db'));
    store.saveIdentity({
      controllerId: 'controller-1',
      server: 'https://switch.example.com',
      name: 'box',
      enrolledAt: '2026-01-01T00:00:00.000Z',
    });
    store.close();
    await new FileSecretStore(dataLayout(dir).secrets).set(CONTROLLER_CREDENTIAL, 'swcc_test');
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) =>
        url.endsWith('/token')
          ? new Response(
              JSON.stringify({
                access_token: 'swct_test',
                expires_at: new Date(Date.now() + 3_600_000).toISOString(),
              }),
              { status: 200 }
            )
          : new Response(
              JSON.stringify({
                error: { code: 'validation_error', message: 'name too long', retryable: false },
              }),
              { status: 422 }
            )
      )
    );
    expect(await main(['set-info', '--name', 'box', '--data-dir', dir])).toBe(EXIT_FAILURE);
    vi.unstubAllGlobals();
    expect(lastLine()).toBe('switch-agent-controller: validation_error: name too long');
    const reopened = ControllerStore.open(join(dir, 'controller.db'));
    expect(reopened.identity()?.name).toBe('box');
    reopened.close();
  });

  it('exits 2 when it is not enrolled', async () => {
    expect(await main(['run', '--data-dir', dir, '--shared-host-bundle', bundle])).toBe(
      EXIT_CONFIGURATION
    );
    expect(lastLine()).toMatch(/not enrolled/);
  });

  it('keeps the sessions of a controller with a data directory of its own in it', async () => {
    await main(['run', '--data-dir', dir, '--shared-host-bundle', bundle]);
    expect(process.env[SDK_SESSIONS_DIR_ENV]).toBe(join(dir, 'sdk-sessions'));
    expect(statSync(join(dir, 'sdk-sessions')).isDirectory()).toBe(true);
  });

  it("leaves a Console controller's sessions where Console reads them", async () => {
    await main(['run', '--data-dir', dir, '--shared-host-bundle', bundle, '--updated-by-console']);
    expect(process.env[SDK_SESSIONS_DIR_ENV]).toBeUndefined();
  });
});

describe('announceUpdate', () => {
  const published = (async () =>
    new Response(
      JSON.stringify([
        {
          tag_name: 'switch-agent-controller-v0.33.4',
          draft: false,
          prerelease: false,
          assets: [
            {
              name: 'switch-agent-controller-0.33.4.tgz',
              browser_download_url: 'https://example.invalid/switch-agent-controller-0.33.4.tgz',
            },
          ],
        },
      ])
    )) as unknown as typeof fetch;

  function logged() {
    const lines: string[] = [];
    return { lines, log: createLogger({ level: 'debug', write: (line) => void lines.push(line) }) };
  }

  it('offers a newer stable release to a stable build', async () => {
    const { lines, log } = logged();
    await announceUpdate(log, '/data', '0.33.3', published);
    expect(lines.join('')).toContain(
      'switch-agent-controller 0.33.4 is available (this is 0.33.3)'
    );
  });

  it('offers nothing to a development build, which a stable release would take back to older code', async () => {
    const { lines, log } = logged();
    let asked = false;
    await announceUpdate(log, '/data', '0.33.4-dev.997.g84b768d', (async (...args) => {
      asked = true;
      return published(...args);
    }) as typeof fetch);
    expect(asked).toBe(false);
    expect(lines).toEqual([]);
  });
});

describe('updateCommand', () => {
  it('refuses on a development build before it looks for a release, with or without --check', async () => {
    const fetched = vi.spyOn(globalThis, 'fetch');
    try {
      for (const args of [['--check'], []])
        await expect(updateCommand(args, '0.33.4-dev.997.g84b768d')).rejects.toThrow(
          /This is a development build, 0.33.4-dev.997.g84b768d: it follows the development build its Switch server names/
        );
      expect(fetched).not.toHaveBeenCalled();
    } finally {
      fetched.mockRestore();
    }
  });
});

describe('infoChange', () => {
  it('trims, clears a blank description, and keeps to the limits', () => {
    expect(infoChange({ name: ' box ' })).toEqual({ name: 'box' });
    expect(infoChange({ description: '  ' })).toEqual({ description: null });
    expect(infoChange({ name: 'x'.repeat(200), description: 'y'.repeat(500) })).toEqual({
      name: 'x'.repeat(200),
      description: 'y'.repeat(500),
    });
    expect(() => infoChange({ name: 'x'.repeat(201) })).toThrow(/at most 200/);
    expect(() => infoChange({ description: 'y'.repeat(501) })).toThrow(/at most 500/);
  });
});

describe('isSupervised', () => {
  it('restarts on 7 under the separate-users service, launchd, or anything systemd runs', () => {
    expect(isSupervised(null, false, {})).toBe(false);
    expect(
      isSupervised(
        {
          v: 1,
          user: 'builder',
          uid: 1001,
          gid: 990,
          dataDir: '/var/lib/controller',
          agentsDir: '/var/lib/switch-agents/1001',
          agentUsers: 4,
          node: '/usr/bin/node',
          bundle: '/opt/shared-host.mjs',
          releasesDir: null,
        },
        false,
        {}
      )
    ).toBe(true);
    expect(isSupervised(null, true, {})).toBe(true);
    expect(isSupervised(null, false, { INVOCATION_ID: 'abc' })).toBe(true);
  });
});

const NPM = { run: vi.fn(), node: 'node', cacheDir: 'cache', env: {} };

describe('installerFor', () => {
  let root: string;
  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), 'installer-for-'));
  });
  afterEach(() => rmSync(root, { recursive: true, force: true }));

  it('says a Windows controller does not update itself, whatever it runs from', async () => {
    const installer = await installerFor(null, null, NPM, 'win32');
    expect(installer.unavailable).toMatch(/Linux and macOS only/);
  });

  it.skipIf(process.platform === 'win32')(
    'installs into the releases directory a service runs through',
    async () => {
      const releasesDir = join(root, 'releases');
      mkdirSync(releasesDir);
      expect((await installerFor(null, releasesDir, NPM, 'linux')).unavailable).toMatch(
        /no current link/
      );
      symlinkSync(join(root, 'prefix'), join(releasesDir, 'current'));
      const installer = await installerFor(null, releasesDir, NPM, 'linux');
      expect(installer.unavailable).toBeNull();
      expect(installer).toBeInstanceOf(ReleasesDirInstaller);
    }
  );
});

describe.skipIf(process.platform === 'win32')('planServiceReleases', () => {
  let root: string;
  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), 'service-releases-'));
  });
  afterEach(() => rmSync(root, { recursive: true, force: true }));

  const cliIn = (prefix: string) =>
    join(prefix, 'lib', 'node_modules', 'switch-agent-controller', 'dist', 'cli.js');

  it('runs an npm install through <data dir>/releases', async () => {
    const dir = join(root, 'data', 'releases');
    expect(await planServiceReleases(cliIn('/home/me/.local'), dir)).toEqual({
      dir,
      prefix: '/home/me/.local',
    });
  });

  it('has none for a checkout', async () => {
    expect(await planServiceReleases('/src/switch/console/dist/cli.js', root)).toBeNull();
  });

  it('runs again from a release of its own directory, and refuses another setup’s', async () => {
    const own = join(root, 'data', 'releases');
    const other = join(root, 'var', 'releases');
    for (const dir of [own, other]) {
      mkdirSync(join(dir, '0.31.0'), { recursive: true });
      symlinkSync(join(dir, '0.31.0'), join(dir, 'current'));
    }
    expect(await planServiceReleases(cliIn(join(own, '0.31.0')), own)).toEqual({
      dir: own,
      prefix: join(own, '0.31.0'),
    });
    await expect(planServiceReleases(cliIn(join(other, '0.31.0')), own)).rejects.toThrow(
      /releases directory of another setup/
    );
  });
});

describe('box mode', () => {
  it('refuses a box image without --box, and --box outside one, for every command', async () => {
    for (const command of ['run', 'enroll', 'status']) {
      expect(await main([command, '--box'], false)).toBe(EXIT_CONFIGURATION);
      expect(lastLine()).toBe(
        'switch-agent-controller: --box is only for the box image, which this is not.'
      );
      expect(await main([command], true)).toBe(EXIT_CONFIGURATION);
      expect(lastLine()).toBe(
        'switch-agent-controller: This is a box image: the controller runs here only in box mode (--box).'
      );
    }
  });

  it('outside box mode, knows none of the box-only commands or flags', async () => {
    expect(await main(['launcher', '--data-dir', dir], false)).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toBe("switch-agent-controller: Unknown command 'launcher'.");
    for (const flag of ['--launcher-socket', '--agents-data-dir', '--agents-workspaces']) {
      expect(await main(['run', flag, join(dir, 'x')], false)).toBe(EXIT_CONFIGURATION);
      expect(lastLine()).toMatch(new RegExp(`^switch-agent-controller: Unknown option '${flag}'`));
    }
    expect(await main(['run', '--operator-exec'], false)).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toMatch(/^switch-agent-controller: Unknown option '--operator-exec'/);
    for (const flag of ['--live', '--json']) {
      expect(await main(['status', flag], false)).toBe(EXIT_CONFIGURATION);
      expect(lastLine()).toMatch(new RegExp(`^switch-agent-controller: Unknown option '${flag}'`));
    }
  });

  it('outside box mode, leaves the gateway proxy variable alone', async () => {
    process.env.SWITCH_CONTROLLER_GATEWAY_PROXY = 'http://proxy.example:3128';
    try {
      await main(['run', '--no-such-flag'], false);
      await main(['status', '--data-dir', join(dir, 'none')], false);
      expect(process.env.SWITCH_CONTROLLER_GATEWAY_PROXY).toBe('http://proxy.example:3128');
    } finally {
      delete process.env.SWITCH_CONTROLLER_GATEWAY_PROXY;
    }
  });

  it('takes --box out of the arguments, and leaves desktop and self-installed arguments as they are', () => {
    expect(boxModeFrom(['--data-dir', '/data', '--box', '--updated-by-console'], true)).toEqual({
      box: true,
      rest: ['--data-dir', '/data', '--updated-by-console'],
    });
    expect(boxModeFrom(['--data-dir', '/data'], false)).toEqual({
      box: false,
      rest: ['--data-dir', '/data'],
    });
  });
});

describe('in box mode', () => {
  it('reads the live status file for status --live and --json, and nothing else', async () => {
    expect(await main(['status', '--box', '--live', '--live-dir', dir], true)).toBe(EXIT_FAILURE);
    expect(lastLine()).toBe(
      `No live status in ${dir}: the controller is not running here, or has not written one yet.`
    );
    expect(await main(['status', '--box', '--live-dir', dir], true)).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toBe(
      'switch-agent-controller: --live-dir and --since go with --live or --json.'
    );
  });

  it('takes the gateway proxy out of the environment before any command', async () => {
    process.env.SWITCH_CONTROLLER_GATEWAY_PROXY = 'http://proxy.example:3128';
    try {
      await main(['status', '--box', '--live', '--live-dir', dir], true);
      expect(process.env).not.toHaveProperty('SWITCH_CONTROLLER_GATEWAY_PROXY');
    } finally {
      delete process.env.SWITCH_CONTROLLER_GATEWAY_PROXY;
    }
  });

  it('sends no device id', async () => {
    const out: string[] = [];
    vi.spyOn(process.stdout, 'write').mockImplementation((chunk) => {
      out.push(String(chunk));
      return true;
    });
    expect(await main(['--device-id', '--device-root', dir, '--box'], true)).toBe(EXIT_OK);
    expect(out.join('')).toBe('\n');
  });

  it('refuses operator exec unless the template marks a split test box', async () => {
    expect(await main(['run', '--box', '--operator-exec'], true)).toBe(EXIT_CONFIGURATION);
    expect(lastLine()).toMatch(/--operator-exec is for test boxes only/);
  });
});
