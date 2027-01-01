import { type ChildProcess, spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { homedir } from 'node:os';
import { createInterface } from 'node:readline';
import {
  consoleLoginCommandOf,
  opencodeV1DatabaseEnv,
  providerRuntime,
} from '@switch-console/agent-providers';
import { resolveExecFileSpawn } from '@switch-console/core/exec';
import { signInSnag, tokenNotSavedMessage } from '@switch-console/plugins/provider-login';
import { events } from '@main/lib/events';
import { log } from '@main/lib/logger';
import { requireProvider } from '@shared/core/providers/agent-provider-registry';
import { providerLoginExitChannel, providerLoginLineChannel } from '@shared/events/appEvents';
import { localDependencyManager } from '../dependencies/dependency-managers';

const SAFE_LOGIN_COMMAND = /^[A-Za-z0-9._-]+(?: [A-Za-z0-9._-]+)*$/;

function parseLoginCommand(loginCommand: string): [string, ...string[]] {
  const trimmed = loginCommand.trim();
  if (!SAFE_LOGIN_COMMAND.test(trimmed))
    throw new Error(`Refusing to run unsafe provider sign-in command: ${loginCommand}`);
  return trimmed.split(' ') as [string, ...string[]];
}

interface LoginExit {
  providerId: string;
  exitCode: number | null;
  error: string | null;
}

/**
 * Runs a provider's own sign-in command on this computer, one attempt at a
 * time, relaying what it writes.
 *
 * It spawns the CLI directly (never through a shell) using this process's
 * login-shell PATH, so the CLI signed in is the one the agent controller and
 * its sessions will use. Stdin is kept open rather than closed: a command that
 * waits for its browser round trip would read a closed stdin as being
 * cancelled.
 *
 * What it writes can say more than its exit code (`signInSnag`): a request
 * for a device code GitHub refused is run once more, and a sign-in that kept
 * no token fails, though it exits 0. A keychain prompt it raises is the
 * person's to answer: Switch does not let it keep the token in plain text in
 * their own Copilot settings.
 */
class ProviderLoginRunner {
  private current: { attemptId: string; child: ChildProcess } | null = null;
  private readonly exitListeners = new Set<(event: LoginExit) => void>();

  onExit(listener: (event: LoginExit) => void): () => void {
    this.exitListeners.add(listener);
    return () => this.exitListeners.delete(listener);
  }

  start(providerId: string): { attemptId: string } {
    const provider = requireProvider(providerId);
    // The command for the CLI found here: an older runtime of a provider can
    // sign in with a command of its own, and one whose sign-in is a terminal
    // app is run by its device flow, where it has one.
    const dependency = localDependencyManager.get(providerId);
    const loginCommand = consoleLoginCommandOf(providerRuntime(providerId), dependency?.path ?? '');
    // Pi: no sign-in is run, since its own offers a Claude subscription. It takes a key.
    if (loginCommand === null)
      throw new Error(`${provider.cliLabel} signs in only with an API key given to it.`);
    parseLoginCommand(loginCommand);
    // Only OpenCode 1 is given a database of its own; OpenCode 2 reads the shared one.
    const opencode1 =
      providerId === 'opencode' && !(Number.parseInt(dependency?.version ?? '', 10) >= 2);
    this.cancel();
    const attemptId = randomUUID();
    this.run({
      attemptId,
      providerId,
      name: provider.cliLabel,
      loginCommand,
      env: opencode1 ? { ...process.env, ...opencodeV1DatabaseEnv(process.env) } : process.env,
      retried: false,
    });
    return { attemptId };
  }

  /** Runs one try of an attempt's command, and once more where its output says to. */
  private run(attempt: {
    attemptId: string;
    providerId: string;
    name: string;
    loginCommand: string;
    env: NodeJS.ProcessEnv;
    retried: boolean;
  }): void {
    const { attemptId, providerId, loginCommand } = attempt;
    const [command, ...args] = parseLoginCommand(loginCommand);
    const windows = process.platform === 'win32';
    let spec: ReturnType<typeof resolveExecFileSpawn>;
    try {
      spec = resolveExecFileSpawn({
        command,
        args,
        platform: process.platform,
        env: attempt.env,
        fileExists: existsSync,
      });
    } catch (error) {
      const message = `Could not run ${loginCommand}: ${error instanceof Error ? error.message : String(error)}`;
      log.warn('A provider sign-in command failed', { provider: providerId, error: message });
      events.emit(providerLoginExitChannel, { attemptId, exitCode: null, error: message });
      return;
    }
    const child = spawn(spec.command, spec.args, {
      cwd: homedir(),
      env: attempt.env,
      stdio: ['pipe', 'pipe', 'pipe'],
      detached: !windows,
      windowsHide: true,
      windowsVerbatimArguments: spec.windowsVerbatimArguments,
    });
    this.current = { attemptId, child };
    log.info('Running a provider sign-in command', {
      provider: providerId,
      attemptId,
      retried: attempt.retried,
    });
    /** What it wrote, for `signInSnag`: the last lines are enough. */
    const written: string[] = [];
    const relay = (stream: NodeJS.ReadableStream | null) => {
      if (!stream) return;
      createInterface({ input: stream, crlfDelay: Infinity }).on('line', (line) => {
        if (!line.trim()) return;
        written.push(line);
        if (written.length > 50) written.shift();
        events.emit(providerLoginLineChannel, { attemptId, line });
      });
    };
    relay(child.stdout);
    relay(child.stderr);
    let ended = false;
    const end = (exitCode: number | null, error: string | null) => {
      if (ended) return;
      ended = true;
      if (this.current?.child === child) this.current = null;
      if (error) log.warn('A provider sign-in command failed', { provider: providerId, error });
      events.emit(providerLoginExitChannel, { attemptId, exitCode, error });
      for (const listener of this.exitListeners) listener({ providerId, exitCode, error });
    };
    child.once('error', (error) => end(null, `Could not run ${loginCommand}: ${error.message}`));
    // `close`, not `exit`: its last lines are read once its output has ended.
    child.once('close', (code, signal) => {
      if (signal) return end(code, `${loginCommand} was stopped (${signal}).`);
      // Copilot's own snags (GitHub's device-code refusal, a token not kept):
      // any other provider's sign-in ends on its exit code alone, as before.
      const snag = providerId === 'copilot' ? signInSnag(written) : null;
      if (snag === 'retry' && !attempt.retried && this.current?.child === child) {
        log.info('A provider sign-in was refused a device code; trying once more', {
          provider: providerId,
          attemptId,
        });
        ended = true;
        events.emit(providerLoginLineChannel, {
          attemptId,
          line: 'GitHub refused the first request for a code. Trying once more…',
        });
        this.run({ ...attempt, retried: true });
        return;
      }
      if (snag === 'token-not-saved') return end(code, tokenNotSavedMessage(attempt.name));
      end(code, null);
    });
  }

  /**
   * Types a line into the attempt's sign-in command: the code a CLI asks for
   * when its browser round trip ends on a page that shows one to paste. A
   * line for an attempt that has ended or been replaced is refused.
   */
  input(attemptId: string, line: string): void {
    const running = this.current;
    if (running?.attemptId !== attemptId || !running.child.stdin?.writable)
      throw new Error('That sign-in has already ended. Start it again.');
    running.child.stdin.write(`${line.trim()}\n`);
  }

  /** Ends the attempt in progress, with everything it started. */
  cancel(): void {
    const running = this.current;
    if (!running) return;
    this.current = null;
    const { child } = running;
    try {
      if (process.platform !== 'win32' && child.pid !== undefined)
        process.kill(-child.pid, 'SIGTERM');
      else child.kill();
    } catch {
      // Already gone.
    }
  }
}

export const providerLoginRunner = new ProviderLoginRunner();
