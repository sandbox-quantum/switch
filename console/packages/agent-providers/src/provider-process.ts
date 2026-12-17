import {
  type ChildProcess,
  execFile,
  type ExecFileOptions,
  spawn,
  type SpawnOptions,
} from 'node:child_process';
import { constants, existsSync } from 'node:fs';
import { access } from 'node:fs/promises';
import { delimiter, isAbsolute, join } from 'node:path';
import { promisify } from 'node:util';
import {
  resolveExecFileSpawn,
  resolveWindowsCommandPath,
} from '@switch-console/shared/windows-spawn';
import { killProcessTree } from './host/process-fence';

/**
 * Starting a provider's CLI, wherever it was installed from.
 *
 * On Windows a CLI installed with npm is a `.cmd` file, which Node refuses to
 * start without a shell; it goes through `cmd.exe /d /s /c` with its command
 * line quoted by hand instead (`resolveExecFileSpawn`), never `shell: true`.
 * A bare name is looked up on PATH with PATHEXT, as cmd.exe would. Elsewhere,
 * and for a plain `.exe`, nothing changes.
 */
function resolved(command: string, args: readonly string[], env: NodeJS.ProcessEnv | undefined) {
  return resolveExecFileSpawn({
    command,
    args: [...args],
    platform: process.platform,
    env: env ?? process.env,
    fileExists: existsSync,
  });
}

export function spawnProvider(
  command: string,
  args: readonly string[],
  options: SpawnOptions
): ChildProcess {
  const target = resolved(command, args, options.env);
  const child = spawn(target.command, target.args, {
    ...options,
    windowsHide: true,
    windowsVerbatimArguments: target.windowsVerbatimArguments,
  });
  running.add(child);
  const ended = () => running.delete(child);
  child.once('exit', ended);
  child.once('error', ended);
  return child;
}

/** The provider processes `spawnProvider` started that have not exited. */
const running = new Set<ChildProcess>();

/** Synchronous cleanups (such as removing temp config homes) to run on termination. */
const cleanups = new Set<() => void>();

const TERMINATIONS = ['SIGTERM', 'SIGINT', 'SIGHUP'] as const;

/**
 * Registers a synchronous cleanup to run if a termination signal ends the
 * process while `stopProvidersOnTermination` is active. Returns a function
 * that unregisters the cleanup once normal teardown handles it.
 */
export function onProviderTermination(cleanup: () => void): () => void {
  cleanups.add(cleanup);
  return () => {
    cleanups.delete(cleanup);
  };
}

/**
 * Runs every registered termination cleanup synchronously, ignoring errors so
 * shutdown is never blocked. Safe to call from signal or `process.on('exit')`
 * handlers.
 */
export function runProviderCleanups(): void {
  for (const cleanup of [...cleanups]) {
    cleanups.delete(cleanup);
    try {
      cleanup();
    } catch {
      // Best-effort: never block process exit or re-raising the termination signal.
    }
  }
}

/**
 * For a process that runs one short job and is ended from outside when the
 * job overruns (a provider check, a model listing): a signal that ends it
 * ends the CLIs it started and runs registered cleanups first. Without this
 * they outlive it, since a `finally` never runs in a process a signal ends,
 * and a server such as `opencode serve` (and its temp config home) would be
 * left behind.
 *
 * The process still ends by the signal, so whoever sent it sees the same
 * result. Windows delivers no such signal to handle.
 */
export function stopProvidersOnTermination(): void {
  for (const signal of TERMINATIONS)
    process.once(signal, () => {
      for (const child of running) child.kill('SIGKILL');
      runProviderCleanups();
      process.kill(process.pid, signal);
    });
}

/**
 * The file a command runs from, found the way `spawnProvider` and
 * `execProvider` find it: on Windows through the session's whole environment
 * (`Path` in any case, PATHEXT), elsewhere on its PATH. An absolute path is
 * itself if it exists. Null when nothing is found.
 */
export async function commandOnPath(
  command: string,
  env: NodeJS.ProcessEnv,
  platform: NodeJS.Platform = process.platform,
  fileExists: (path: string) => boolean = existsSync
): Promise<string | null> {
  if (platform === 'win32') return resolveWindowsCommandPath({ command, env, fileExists });
  if (isAbsolute(command)) return fileExists(command) ? command : null;
  return findOnPath(command, env.PATH);
}

export async function execProvider(
  command: string,
  args: readonly string[],
  options: ExecFileOptions
): Promise<{ stdout: string; stderr: string }> {
  const target = resolved(command, args, options.env);
  const run = promisify(execFile)(target.command, target.args, {
    ...options,
    encoding: 'utf8',
    windowsHide: true,
    windowsVerbatimArguments: target.windowsVerbatimArguments,
  });
  // Nothing is ever written to it, and a CLI that reads stdin when it is not
  // a terminal (`claude -p` does) would otherwise wait for an end that never
  // comes: closed, it reads nothing and goes on at once.
  run.child.stdin?.end();
  return run as Promise<{ stdout: string; stderr: string }>;
}

/**
 * The file `name` runs from, looked up in the directories of `path`: the first
 * executable one, or on Windows the first with an extension from PATHEXT, as
 * cmd.exe finds it (npm's extensionless shell script beside `claude.cmd` is
 * not one Windows can run).
 */
export async function findOnPath(name: string, path: string | undefined): Promise<string | null> {
  if (process.platform === 'win32')
    return resolveWindowsCommandPath({
      command: name,
      env: { PATH: path ?? '', PATHEXT: process.env.PATHEXT },
      fileExists: existsSync,
    });
  for (const directory of (path ?? '').split(delimiter).filter(Boolean)) {
    const candidate = join(directory, name);
    try {
      await access(candidate, constants.X_OK);
      return candidate;
    } catch {
      continue;
    }
  }
  return null;
}

/**
 * Ends a provider process. On Windows the child may be the `cmd.exe` a
 * `.cmd` CLI runs under, and killing it alone would leave the CLI running,
 * so the whole tree goes; there is no gentler signal to send there.
 */
export function stopProvider(child: ChildProcess, signal: NodeJS.Signals): void {
  if (process.platform !== 'win32' || !child.pid) {
    child.kill(signal);
    return;
  }
  const pid = child.pid;
  killProcessTree(pid).catch((error: unknown) => {
    // The PowerShell query the tree walk needs can fail or stall; taskkill
    // walks the tree itself, so the CLI under `cmd.exe` is not left running
    // holding the pipes of the process waiting on it.
    console.error(`Could not stop the provider process (pid ${pid}): ${String(error)}`);
    execFile('taskkill', ['/pid', String(pid), '/t', '/f'], { windowsHide: true }, (failure) => {
      if (!failure) return;
      console.error(
        `taskkill could not stop the provider process (pid ${pid}): ${String(failure)}`
      );
      child.kill(signal);
    });
  });
}
