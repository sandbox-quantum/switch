import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import { setGrokBuildEnabled } from '@switch-console/shared';
import { afterEach, describe, expect, it } from 'vitest';
import { loginShellPath, withInstallBinDirs, withUserBinDirs } from './login-path';

const dirs: string[] = [];

afterEach(async () => {
  await Promise.all(dirs.splice(0).map((dir) => rm(dir, { recursive: true, force: true })));
});

/** A "shell" that ignores its arguments and runs `script`, as a login shell's init might around the PATH. */
async function fakeShell(script: string): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), 'login-path-'));
  dirs.push(dir);
  const shell = join(dir, 'shell');
  await writeFile(shell, `#!/bin/sh\n${script}\n`, { mode: 0o755 });
  return shell;
}

describe.skipIf(process.platform === 'win32')("the login shell's PATH", () => {
  it('adds what the shell has after what the controller was given, past whatever the shell prints', async () => {
    const shell = await fakeShell(
      `echo "Welcome back"; printf '\\n__SWITCH_LOGIN_PATH__/opt/homebrew/bin:/usr/bin\\n'`
    );
    expect(await loginShellPath(shell, '/venv/bin:/usr/bin:/bin')).toBe(
      '/venv/bin:/usr/bin:/bin:/opt/homebrew/bin'
    );
  });

  it("puts the shell's PATH first over launchd's bare default, so Homebrew's tools win", async () => {
    const shell = await fakeShell(
      `printf '\\n__SWITCH_LOGIN_PATH__/opt/homebrew/bin:/usr/bin:/bin\\n'`
    );
    expect(await loginShellPath(shell, '/usr/bin:/bin:/usr/sbin:/sbin')).toBe(
      '/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'
    );
  });

  it('is null when the shell fails or does not say', async () => {
    expect(await loginShellPath(await fakeShell('exit 1'), '/usr/bin')).toBeNull();
    expect(await loginShellPath(await fakeShell('echo nothing useful'), '/usr/bin')).toBeNull();
    expect(await loginShellPath(join(tmpdir(), 'no-such-shell'), '/usr/bin')).toBeNull();
  });

  it('gives up on a profile that hangs and ignores SIGTERM, without waiting on it', async () => {
    const shell = await fakeShell("trap '' TERM; sleep 30");
    const started = Date.now();
    expect(await loginShellPath(shell, '/usr/bin', 300)).toBeNull();
    expect(Date.now() - started).toBeLessThan(5_000);
  });

  it('does not wait for what the profile leaves running once the PATH is out', async () => {
    const shell = await fakeShell(
      `printf '\\n__SWITCH_LOGIN_PATH__/opt/bin\\n'; trap '' TERM; sleep 30`
    );
    const started = Date.now();
    expect(await loginShellPath(shell, '/usr/bin', 10_000)).toBe('/usr/bin:/opt/bin');
    expect(Date.now() - started).toBeLessThan(5_000);
  });
});

describe('withUserBinDirs', () => {
  it('adds ~/.local/bin after the PATH when it exists and is missing', async () => {
    const home = await mkdtemp(join(tmpdir(), 'login-path-home-'));
    dirs.push(home);
    expect(withUserBinDirs('/usr/bin', home)).toBe('/usr/bin');
    await mkdir(join(home, '.local', 'bin'), { recursive: true });
    const bin = join(home, '.local', 'bin');
    expect(withUserBinDirs('/usr/bin', home)).toBe(['/usr/bin', bin].join(delimiter));
    const already = [bin, '/usr/bin'].join(delimiter);
    expect(withUserBinDirs(already, home)).toBe(already);
    const opencode = join(home, '.opencode', 'bin');
    await mkdir(opencode, { recursive: true });
    expect(withUserBinDirs(already, home)).toBe([already, opencode].join(delimiter));
  });

  it("adds Grok Build's ~/.grok/bin, where its installer puts grok and agent, with grok_build on", async () => {
    const home = await mkdtemp(join(tmpdir(), 'login-path-home-'));
    dirs.push(home);
    const grok = join(home, '.grok', 'bin');
    await mkdir(grok, { recursive: true });
    expect(withUserBinDirs('/usr/bin', home)).toBe('/usr/bin');
    setGrokBuildEnabled(true);
    try {
      expect(withUserBinDirs('/usr/bin', home)).toBe(['/usr/bin', grok].join(delimiter));
    } finally {
      setGrokBuildEnabled(false);
    }
  });
});

describe('withInstallBinDirs', () => {
  it('adds the folders Switch installs CLIs into, whether or not they exist yet', () => {
    const home = join(tmpdir(), 'login-path-no-such-home');
    const bin = join(home, '.local', 'bin');
    const opencode = join(home, '.opencode', 'bin');
    expect(withInstallBinDirs('/usr/bin', home, 'linux')).toBe(
      ['/usr/bin', bin, opencode, '/home/linuxbrew/.linuxbrew/bin'].join(delimiter)
    );
    expect(withInstallBinDirs([bin, '/usr/bin'].join(delimiter), home, 'darwin')).toBe(
      [bin, '/usr/bin', opencode, '/opt/homebrew/bin', '/usr/local/bin'].join(delimiter)
    );
    expect(withInstallBinDirs('', home, 'win32')).toBe([bin, opencode].join(delimiter));
  });
});
