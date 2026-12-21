import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { emit, spawn, children, consoleLoginCommandOf } = vi.hoisted(() => {
  const children: Array<{ command: string; args: string[]; child: FakeChild }> = [];
  return {
    emit: vi.fn(),
    children,
    consoleLoginCommandOf: vi.fn(() => 'copilot login --device-code'),
    spawn: vi.fn((command: string, args: string[]) => {
      const child = makeChild();
      children.push({ command, args, child });
      return child;
    }),
  };
});

type FakeChild = EventEmitter & {
  stdout: PassThrough;
  stderr: PassThrough;
  stdin: PassThrough;
  pid: number;
  kill: () => void;
};

function makeChild(): FakeChild {
  const child = new EventEmitter() as FakeChild;
  child.stdout = new PassThrough();
  child.stderr = new PassThrough();
  child.stdin = new PassThrough();
  child.pid = 4242;
  child.kill = () => {};
  return child;
}

vi.mock('node:child_process', () => ({ spawn }));
vi.mock('node:fs', () => ({ existsSync: () => false }));
vi.mock('@main/lib/events', () => ({
  events: { emit: (...args: unknown[]) => emit(...args) },
}));
vi.mock('@main/lib/logger', () => ({
  log: { info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
vi.mock('../dependencies/dependency-managers', () => ({
  localDependencyManager: { get: () => ({ path: '/opt/bin/copilot', version: '1.0.124' }) },
}));
vi.mock('@shared/core/providers/agent-provider-registry', () => ({
  requireProvider: (id: string) => ({ id, cliLabel: 'Copilot CLI' }),
}));
vi.mock('@switch-console/agent-providers', () => ({
  consoleLoginCommandOf,
  opencodeV1DatabaseEnv: () => ({}),
  providerRuntime: () => ({}),
}));

const { providerLoginRunner } = await import('./provider-login');

/** Writes `text` as the child's output, then ends it with `code`. */
async function finish(child: FakeChild, text: string, code: number): Promise<void> {
  child.stdout.end(text);
  child.stderr.end();
  await new Promise((resolve) => setTimeout(resolve, 10));
  child.emit('exit', code, null);
  child.emit('close', code, null);
  await new Promise((resolve) => setTimeout(resolve, 10));
}

const exits = () =>
  emit.mock.calls.filter(([channel]) => channel.name === 'provider-login:exit').map(([, e]) => e);
const lines = () =>
  emit.mock.calls
    .filter(([channel]) => channel.name === 'provider-login:line')
    .map(([, e]) => (e as { line: string }).line);

describe('running a provider sign-in from Console', () => {
  beforeEach(() => {
    emit.mockClear();
    spawn.mockClear();
    consoleLoginCommandOf.mockReset();
    consoleLoginCommandOf.mockReturnValue('copilot login --device-code');
    children.splice(0);
  });

  it('asks GitHub for a device code once more when it refuses the first request, in the same attempt', async () => {
    const { attemptId } = providerLoginRunner.start('copilot');
    await finish(
      children[0]!.child,
      'Login failed: Error: Failed to request device code: Bad Request\n',
      1
    );
    expect(children).toHaveLength(2);
    expect(children[1]).toMatchObject({ command: 'copilot', args: ['login', '--device-code'] });
    expect(exits()).toEqual([]);
    expect(lines()).toContain('GitHub refused the first request for a code. Trying once more…');
    await finish(
      children[1]!.child,
      'To authenticate, visit https://github.com/login/device and enter code ABCD-1234\nSigned in successfully as octocat.\n',
      0
    );
    expect(exits()).toEqual([{ attemptId, exitCode: 0, error: null }]);
  });

  it('refuses a sign-in command containing shell metacharacters or path injection', () => {
    for (const unsafe of [
      '/usr/bin/tool; id > /tmp/out # auth login',
      'copilot login; id',
      'copilot $(id)',
      'copilot `id`',
      'copilot & calc',
      'copilot | sh',
      'copilot\nid',
    ]) {
      consoleLoginCommandOf.mockReturnValueOnce(unsafe);
      expect(() => providerLoginRunner.start('copilot')).toThrow(
        /Refusing to run unsafe provider sign-in command/
      );
    }
    expect(spawn).not.toHaveBeenCalled();
  });

  it("reads no other provider's output for Copilot's snags: its exit code alone ends it, as before", async () => {
    const { attemptId } = providerLoginRunner.start('codex');
    await finish(
      children[0]!.child,
      'Failed to request device code: Bad Request\nLogin succeeded, but the token was not saved.\n',
      0
    );
    expect(children).toHaveLength(1);
    expect(exits()).toEqual([{ attemptId, exitCode: 0, error: null }]);
  });

  it('tries only once more: a second refusal ends the attempt with what it said', async () => {
    const { attemptId } = providerLoginRunner.start('copilot');
    const refused = 'Login failed: Error: Failed to request device code: Bad Request\n';
    await finish(children[0]!.child, refused, 1);
    await finish(children[1]!.child, refused, 1);
    expect(children).toHaveLength(2);
    expect(exits()).toEqual([{ attemptId, exitCode: 1, error: null }]);
  });

  it('fails a sign-in that kept no token, though the command exits 0', async () => {
    const { attemptId } = providerLoginRunner.start('copilot');
    await finish(
      children[0]!.child,
      'To authenticate, visit https://github.com/login/device and enter code ABCD-1234\n' +
        'Waiting for authorization...\n' +
        'Login succeeded, but the token was not saved. Install a system keychain or rerun login and accept plaintext storage.\n',
      0
    );
    expect(children).toHaveLength(1);
    const [exit] = exits() as Array<{ attemptId: string; exitCode: number; error: string }>;
    expect(exit).toMatchObject({ attemptId, exitCode: 0 });
    expect(exit!.error).toMatch(
      /^Copilot CLI signed you in but could not keep the login: it found no system keychain/
    );
  });
});
