import type { ChildProcess } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { rm } from 'node:fs/promises';
import { createServer } from 'node:net';
import { ProviderUnavailableError } from '../adapter';
import { spawnProvider, stopProvider } from '../provider-process';
import type { OpencodeConfigFile } from './config';
import { prepareOpencodeHome } from './home';
import { opencodeV1DatabaseEnv } from './v1-database';

const READY_PREFIX = 'opencode server listening';

export interface OpencodeServerHandle {
  url: string;
  /** HTTP Basic, username `opencode`, password from `OPENCODE_SERVER_PASSWORD`. */
  authorization: string;
  process: ChildProcess;
  configHome: string;
}

/**
 * A skill to place in the session's isolated config home.
 *
 * `name` has to be the skill's own frontmatter name: OpenCode discovers
 * `skills/<name>/SKILL.md` and rejects a skill whose folder disagrees with it.
 */
export interface OpencodeSkill {
  name: string;
  content: string;
  files?: Record<string, string>;
}

export interface StartServerInput {
  binaryPath: string;
  cwd: string;
  env: Record<string, string>;
  config: OpencodeConfigFile;
  startupTimeoutMs: number;
  /**
   * Managed skills to load in addition to the execution host's native skills.
   */
  skills: OpencodeSkill[];
}

export async function findFreePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const probe = createServer();
    probe.on('error', reject);
    probe.listen(0, '127.0.0.1', () => {
      const address = probe.address();
      if (address === null || typeof address === 'string') {
        probe.close(() => reject(new Error('could not determine a free port')));
        return;
      }
      const { port } = address;
      probe.close(() => resolve(port));
    });
  });
}

export async function startOpencodeServer(input: StartServerInput): Promise<OpencodeServerHandle> {
  const password = randomBytes(24).toString('base64url');
  const port = await findFreePort();
  const databaseEnv = opencodeV1DatabaseEnv(input.env);
  const configHome = await prepareOpencodeHome(input.config, input.skills, input.env, input.cwd);

  const child = spawnProvider(
    input.binaryPath,
    ['serve', '--hostname=127.0.0.1', `--port=${port}`],
    {
      cwd: input.cwd,
      env: {
        ...input.env,
        ...databaseEnv,
        XDG_CONFIG_HOME: configHome,
        OPENCODE_SERVER_PASSWORD: password,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    }
  );

  try {
    const url = await new Promise<string>((resolve, reject) => {
      let output = '';
      let settled = false;
      const finish = (run: () => void) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        run();
      };
      const timer = setTimeout(() => {
        finish(() => {
          stopProvider(child, 'SIGKILL');
          reject(
            new ProviderUnavailableError(
              'opencode',
              `server did not start within ${input.startupTimeoutMs}ms: ${output.trim()}`
            )
          );
        });
      }, input.startupTimeoutMs);

      child.stdout?.on('data', (chunk: Buffer) => {
        output = (output + chunk.toString()).slice(-8000);
        for (const line of output.split('\n')) {
          if (!line.startsWith(READY_PREFIX)) continue;
          const match = line.match(/on\s+(https?:\/\/\S+)/);
          if (!match?.[1]) continue;
          finish(() => resolve(match[1] as string));
          return;
        }
      });
      child.stderr?.on('data', (chunk: Buffer) => {
        output = (output + chunk.toString()).slice(-8000);
      });
      child.on('error', (error) => {
        finish(() =>
          reject(new ProviderUnavailableError('opencode', 'could not spawn', { cause: error }))
        );
      });
      child.on('exit', (code) => {
        finish(() =>
          reject(
            new ProviderUnavailableError(
              'opencode',
              `server exited with code ${code}: ${output.trim()}`
            )
          )
        );
      });
    });

    const authorization = `Basic ${Buffer.from(`opencode:${password}`).toString('base64')}`;
    await waitForHealth(url, authorization, input.startupTimeoutMs);
    return { url, authorization, process: child, configHome };
  } catch (error) {
    await stopOpencodeServer({ process: child, configHome });
    throw error;
  }
}

export async function stopOpencodeServer(
  server: Pick<OpencodeServerHandle, 'process' | 'configHome'>
): Promise<void> {
  await stopOpencodeProcess(server.process);
  await rm(server.configHome, { recursive: true, force: true });
}

/** Stops an OpenCode process, forcing it after two seconds, and releases its pipes. */
export async function stopOpencodeProcess(child: ChildProcess): Promise<void> {
  if (child.pid && child.exitCode === null && child.signalCode === null) {
    await new Promise<void>((resolve, reject) => {
      const kill = setTimeout(() => stopProvider(child, 'SIGKILL'), 2000);
      const timeout = setTimeout(() => {
        cleanup();
        reject(new Error('OpenCode process did not exit after termination.'));
      }, 5000);
      const cleanup = () => {
        clearTimeout(kill);
        clearTimeout(timeout);
        child.removeListener('exit', exited);
      };
      const exited = () => {
        cleanup();
        resolve();
      };
      child.once('exit', exited);
      stopProvider(child, 'SIGTERM');
    });
  }
  // A CLI that outlived its stop (Windows, where it runs under `cmd.exe`)
  // would otherwise hold these pipes open and keep this process alive.
  child.stdout?.destroy();
  child.stderr?.destroy();
}

async function waitForHealth(url: string, authorization: string, timeoutMs: number): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  let lastError = 'no attempt made';
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`${url}/global/health`, {
        headers: { authorization },
        signal: AbortSignal.timeout(Math.min(5000, Math.max(1, deadline - Date.now()))),
      });
      if (response.ok) {
        const body = (await response.json()) as { healthy?: boolean };
        if (body.healthy === true) return;
        lastError = `health reported ${JSON.stringify(body)}`;
      } else {
        lastError = `health returned HTTP ${response.status}`;
      }
    } catch (error) {
      lastError = error instanceof Error ? error.message : String(error);
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new ProviderUnavailableError('opencode', `server never became healthy: ${lastError}`);
}
