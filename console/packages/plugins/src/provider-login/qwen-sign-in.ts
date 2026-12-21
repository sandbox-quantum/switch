import { type ChildProcess, spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { mkdir, mkdtemp, readFile, rm } from 'node:fs/promises';
import { request } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

/**
 * Qwen Code's subscription sign-in ("Qwen Account with Subscription", Qwen
 * OAuth for a Plus or Pro plan from chat.qwen.ai), run for someone signing in
 * from a browser elsewhere. Qwen Code 0.29.7 has no sign-in command (`qwen
 * auth` was removed); its documented way for a machine nobody sits at is its
 * daemon's sign-in routes (`qwen serve`, "Logging in to a remote daemon"),
 * which run Qwen's own device flow against auth.qwen.ai and write the login
 * where Qwen reads it: `$QWEN_HOME/subscription_credentials.json`. So this
 * starts `qwen serve` on a loopback port of its own, with a bearer token of
 * its own and a home of its own, and drives those routes:
 *
 * - `POST /auth/subscription/flows?paywallScene=cli` starts the sign-in;
 * - `GET /auth/subscription/flows/<id>` names the page once Qwen has a
 *   device code (`authorizationUrl`, chat.qwen.ai's page with the code in its
 *   address), then says `ready` once the person signed in, or `error`;
 * - `DELETE` of it ends a sign-in given up.
 *
 * The daemon reaches Qwen through the proxy only with Node's own proxy
 * support on (`NODE_USE_ENV_PROXY`): its sign-in client uses `fetch`, which
 * ignores `HTTPS_PROXY` otherwise (seen with 0.29.7 behind a logging proxy).
 */

/** The file the sign-in ends with, relative to the home Qwen reads `.qwen` in. */
export const QWEN_SUBSCRIPTION_FILE = '.qwen/subscription_credentials.json';

/** How often the daemon is asked how the sign-in stands. */
const POLL_MS = 1_000;
/** How long the daemon is given to start listening. */
const START_MS = 60_000;
/** How long the daemon is given to end once told to, before it is killed. */
const KILL_GRACE_MS = 3_000;
/** Most of the daemon's output kept, for the lines a failure shows. */
const OUTPUT_LIMIT = 64 * 1024;
const LISTENING = /qwen serve listening on (http:\/\/127\.0\.0\.1:\d+)/;

/** Qwen's own error codes for a sign-in, in words a person can act on. */
const QWEN_ERRORS: Record<string, string> = {
  access_denied: 'The sign-in was turned down on the Qwen page.',
  expired_token: 'The code expired before the sign-in was finished. Start it again.',
  rate_limited: 'Qwen is limiting sign-ins for now. Try again in a few minutes.',
  network_error: "Switch Cloud couldn't reach Qwen to finish the sign-in.",
  request_timeout: "Qwen didn't answer in time. Try again.",
};

export type QwenSignInPage = { url: string; userCode: string | null; needsCode: false };

export type QwenSignIn = {
  page: () => QwenSignInPage | null;
  cancel: (reason: string) => void;
  done: Promise<{ files: Record<string, string> }>;
};

type FlowView = {
  id?: unknown;
  status?: unknown;
  authorizationUrl?: unknown;
  errorCode?: unknown;
};

/**
 * Starts Qwen's subscription sign-in with `qwen serve` at `binaryPath`, in a
 * home of its own, with `env` (the caller's, already cleared of other
 * logins); resolves with the login file it wrote, by its path under a home
 * (`QWEN_SUBSCRIPTION_FILE`). Fails with Qwen's words when it ends without
 * one, and ends the daemon on `timeoutMs`, on `signal` and on `cancel`. The
 * login is never logged.
 */
export function startQwenSignIn(input: {
  binaryPath: string;
  env: NodeJS.ProcessEnv;
  timeoutMs: number;
  signal: AbortSignal;
  onPage: (page: QwenSignInPage) => void;
  pollMs?: number;
}): QwenSignIn {
  let page: QwenSignInPage | null = null;
  let stop: (reason: string) => void = () => {};
  let cancelled: string | null = null;
  const done = run();
  done.catch(() => {});

  async function run(): Promise<{ files: Record<string, string> }> {
    const home = await mkdtemp(join(tmpdir(), 'switch-qwen-sign-in-'));
    try {
      return await signIn(home);
    } finally {
      await rm(home, { recursive: true, force: true });
    }
  }

  async function signIn(home: string): Promise<{ files: Record<string, string> }> {
    const token = randomBytes(32).toString('hex');
    const workspace = join(home, 'workspace');
    await mkdir(workspace, { recursive: true, mode: 0o700 });
    const env: NodeJS.ProcessEnv = {
      ...input.env,
      HOME: home,
      QWEN_HOME: join(home, '.qwen'),
      QWEN_SERVER_TOKEN: token,
      NODE_USE_ENV_PROXY: '1',
      NO_PROXY: [input.env.NO_PROXY, '127.0.0.1', 'localhost'].filter(Boolean).join(','),
      QWEN_CODE_SKIP_UPDATE_CHECK_ONCE: 'true',
      QWEN_USAGE_STATISTICS_ENABLED: 'false',
    };
    delete env.QWEN_RUNTIME_DIR;
    delete env.XDG_CONFIG_HOME;

    let child: ChildProcess | null = null;
    let output = '';
    let flowId: string | null = null;
    let base: string | null = null;

    const call = (method: string, path: string): Promise<{ status: number; body: unknown }> =>
      new Promise((resolve, reject) => {
        const req = request(
          `${base}${path}`,
          { method, headers: { authorization: `Bearer ${token}`, accept: 'application/json' } },
          (res) => {
            let text = '';
            res.setEncoding('utf8');
            res.on('data', (chunk: string) => (text += chunk));
            res.on('end', () => {
              let body: unknown = null;
              try {
                body = text ? JSON.parse(text) : null;
              } catch {
                body = null;
              }
              resolve({ status: res.statusCode ?? 0, body });
            });
          }
        );
        req.on('error', reject);
        req.setTimeout(10_000, () => req.destroy(new Error('qwen serve did not answer')));
        req.end();
      });

    const lastLines = () =>
      output
        .split('\n')
        .map((line) => line.trim())
        .filter((line) => line !== '' && !line.includes(token))
        .slice(-6)
        .join('\n') || '(it printed nothing)';

    const kill = () => {
      const running = child;
      if (!running) return;
      child = null;
      const signal = (name: NodeJS.Signals) => {
        try {
          if (running.pid !== undefined) process.kill(-running.pid, name);
          else running.kill(name);
        } catch {
          // Already gone.
        }
      };
      signal('SIGTERM');
      setTimeout(() => signal('SIGKILL'), KILL_GRACE_MS).unref();
    };

    return new Promise((resolve, reject) => {
      let settled = false;
      let poll: NodeJS.Timeout | null = null;
      const finish = (outcome: { files: Record<string, string> } | { error: Error }) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (poll) clearTimeout(poll);
        input.signal.removeEventListener('abort', aborted);
        const end = () => {
          kill();
          if ('files' in outcome) resolve(outcome);
          else reject(outcome.error);
        };
        // A sign-in given up is ended at Qwen's end too, so its code stops working.
        if ('error' in outcome && flowId && base)
          call('DELETE', `/auth/subscription/flows/${flowId}`).then(end, end);
        else end();
      };
      stop = (reason) => finish({ error: new Error(reason) });
      if (cancelled !== null) return stop(cancelled);
      const timer = setTimeout(
        () =>
          finish({
            error: new Error(
              `The sign-in was not finished within ${Math.round(input.timeoutMs / 60_000)} minutes. Start it again.`
            ),
          }),
        input.timeoutMs
      );
      const aborted = () => finish({ error: new Error('The sign-in was stopped.') });
      if (input.signal.aborted) return aborted();
      input.signal.addEventListener('abort', aborted);

      const ask = async () => {
        poll = null;
        if (settled) return;
        let answer: { status: number; body: unknown };
        try {
          answer = await call('GET', `/auth/subscription/flows/${flowId}`);
        } catch (error) {
          return finish({
            error: new Error(`qwen serve stopped answering: ${(error as Error).message}`),
          });
        }
        const view = (answer.body ?? {}) as FlowView;
        if (answer.status !== 200)
          return finish({
            error: new Error(
              `qwen serve lost the sign-in (HTTP ${answer.status}). Start it again.`
            ),
          });
        if (
          typeof view.authorizationUrl === 'string' &&
          view.authorizationUrl.startsWith('https://')
        ) {
          const url = view.authorizationUrl;
          let userCode: string | null = null;
          try {
            userCode = new URL(url).searchParams.get('user_code');
          } catch {
            userCode = null;
          }
          if (!page || page.url !== url) {
            page = { url, userCode, needsCode: false };
            input.onPage(page);
          }
        }
        if (view.status === 'ready') {
          readFile(join(home, QWEN_SUBSCRIPTION_FILE), 'utf8').then(
            (text) =>
              text.trim()
                ? finish({ files: { [QWEN_SUBSCRIPTION_FILE]: text } })
                : finish({
                    error: new Error(`Qwen signed in but left ~/${QWEN_SUBSCRIPTION_FILE} empty.`),
                  }),
            (error: Error) =>
              finish({
                error: new Error(
                  `Qwen signed in but wrote no login at ~/${QWEN_SUBSCRIPTION_FILE}: ${error.message}`
                ),
              })
          );
          return;
        }
        if (view.status === 'error') {
          const code =
            typeof view.errorCode === 'string' ? view.errorCode : 'authentication_failed';
          return finish({
            error: new Error(QWEN_ERRORS[code] ?? `Qwen didn't finish the sign-in (${code}).`),
          });
        }
        poll = setTimeout(() => void ask(), input.pollMs ?? POLL_MS);
      };

      const begin = async (url: string) => {
        base = url;
        let answer: { status: number; body: unknown };
        try {
          answer = await call('POST', '/auth/subscription/flows?paywallScene=cli');
        } catch (error) {
          return finish({
            error: new Error(`qwen serve did not start the sign-in: ${(error as Error).message}`),
          });
        }
        const view = (answer.body ?? {}) as FlowView;
        if (answer.status !== 201 || typeof view.id !== 'string')
          return finish({
            error: new Error(`qwen serve did not start the sign-in (HTTP ${answer.status}).`),
          });
        flowId = view.id;
        void ask();
      };

      const starting = setTimeout(
        () =>
          finish({
            error: new Error(`qwen serve did not start listening. It printed:\n${lastLines()}`),
          }),
        START_MS
      );
      try {
        child = spawn(
          input.binaryPath,
          [
            'serve',
            '--port',
            '0',
            '--hostname',
            '127.0.0.1',
            '--no-web',
            '--require-auth',
            '--workspace',
            workspace,
          ],
          { cwd: home, env, stdio: ['ignore', 'pipe', 'pipe'], detached: true }
        );
      } catch (error) {
        clearTimeout(starting);
        return finish({
          error: new Error(`Could not run qwen serve: ${(error as Error).message}`),
        });
      }
      const read = (chunk: Buffer) => {
        output = (output + chunk.toString('utf8')).slice(-OUTPUT_LIMIT);
        if (base) return;
        const listening = output.match(LISTENING);
        if (listening) {
          clearTimeout(starting);
          void begin(listening[1]!);
        }
      };
      child.stdout?.on('data', read);
      child.stderr?.on('data', read);
      child.once('error', (error) => {
        clearTimeout(starting);
        finish({ error: new Error(`Could not run qwen serve: ${error.message}`) });
      });
      child.once('close', (code, signalName) => {
        clearTimeout(starting);
        child = null;
        finish({
          error: new Error(
            `qwen serve ended (${signalName ?? `exit ${code}`}) before the sign-in did. It printed:\n${lastLines()}`
          ),
        });
      });
    });
  }

  return {
    page: () => page,
    cancel: (reason) => {
      cancelled = reason;
      stop(reason);
    },
    done,
  };
}
