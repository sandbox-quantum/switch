import { chmod, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  generateSealingKeyPair,
  openProviderLogin,
  type SealedLogin,
} from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ControllerApiError } from './api';
import { SIGN_IN_PROXY_RETRY_MS, SIGN_IN_PROXY_WAIT_MS } from './box/gateway-logins';
import { signInProxyEnv } from './box/gateway-proxy';
import {
  type BrowserLoginDeps,
  CHECKING_MESSAGE,
  PROXY_WAIT_MESSAGE,
  signInWithBrowser,
} from './browser-login';
import { silentLogger } from './log';
import type { OperationProgress, ProviderStatus } from './schemas';

const TOKEN = `sk-ant-oat01-${'b'.repeat(40)}AA`;

const FAKE_CLAUDE = `#!/bin/sh
printf '\\033]8;id=1;https://claude.ai/oauth/authorize?code=true\\007https://claude.ai/oauth/authorize?code=true\\033]8;;\\007\\n'
printf ' Paste code here if prompted > '
read code
[ "$code" = "good#code" ] || { echo "OAuth error: invalid code"; exit 1; }
printf '\\n${TOKEN}\\n'
`;

const signedIn: ProviderStatus = {
  provider: 'claude',
  installed: true,
  version: '2.1.0',
  auth: 'ok',
  auth_source: 'sealed',
  checked_at: '2026-01-01T00:00:00Z',
};

let dir: string;

beforeEach(async () => {
  dir = await mkdtemp(join(tmpdir(), 'browser-login-test-'));
});

afterEach(async () => {
  await rm(dir, { recursive: true, force: true });
});

/** A box proxy that answers each ask with the next status, then the last one again. */
function proxyAnswering(...statuses: (number | null)[]) {
  const asked: string[] = [];
  return {
    asked,
    proxy: {
      answer: async (provider: string) => {
        asked.push(provider);
        return statuses.length > 1 ? statuses.shift()! : statuses[0]!;
      },
      retryEveryMs: 10,
      waitAtMostMs: 5_000,
    },
  };
}

async function fakeClaude(): Promise<string> {
  const path = join(dir, 'claude');
  await writeFile(path, FAKE_CLAUDE);
  await chmod(path, 0o755);
  return path;
}

function harness(overrides: Partial<BrowserLoginDeps> & { code?: string } = {}) {
  const reports: OperationProgress[] = [];
  const kept: SealedLogin[] = [];
  const takenUp: string[] = [];
  const verified: boolean[] = [];
  const behind: string[] = [];
  const keys = generateSealingKeyPair();
  let codeSent = false;
  const deps: BrowserLoginDeps = {
    client: {
      operationProgress: async (_id, progress) => {
        reports.push(progress);
        if (progress.sign_in?.needs_code && !codeSent) {
          codeSent = true;
          return { code: overrides.code ?? 'good#code' };
        }
        return null;
      },
      keepBrowserLogin: async (_id, sealed) => {
        kept.push(sealed);
      },
    },
    keys,
    controllerId: 'controller-1',
    binaryPath: async () => null,
    takeUpLogin: async (provider, options) => {
      takenUp.push(provider);
      verified.push(options.verify);
      return { status: signedIn, problem: null };
    },
    // Off by default: the sign-in then waits for its check, as before.
    signedInByItsCli: async () => null,
    checkBehind: async (provider) => {
      takenUp.push(provider);
      verified.push(false);
      behind.push(provider);
      return { status: signedIn, problem: null };
    },
    signal: new AbortController().signal,
    timeoutMs: 20_000,
    progressEveryMs: 20,
    log: silentLogger,
    ...overrides,
  };
  return { deps, reports, kept, takenUp, verified, behind, keys };
}

const unix = process.platform === 'linux' || process.platform === 'darwin';
/** Starting a CLI under a terminal is slow on a loaded machine. */
const SLOW = 30_000;

describe('signInWithBrowser', { timeout: SLOW }, () => {
  it.runIf(unix)(
    'reports the page, types the code sent, keeps the token sealed and takes it up',
    async () => {
      const binary = await fakeClaude();
      const { deps, reports, kept, takenUp, verified, keys } = harness({
        binaryPath: async () => binary,
      });
      expect(await signInWithBrowser('op-1', 'claude', deps)).toEqual({
        outcome: 'succeeded',
        output: { provider: signedIn },
      });
      expect(reports).toContainEqual({
        message: 'Waiting for the code the sign-in page shows',
        sign_in: { url: 'https://claude.ai/oauth/authorize?code=true', needs_code: true },
      });
      expect(kept).toHaveLength(1);
      expect(
        openProviderLogin({
          keys,
          controllerId: 'controller-1',
          provider: 'claude',
          sealed: kept[0]!,
        })
      ).toEqual({ kind: 'setup-token', credential: TOKEN });
      expect(takenUp).toEqual(['claude']);
      // A sealed login is tried with a test prompt as well.
      expect(verified).toEqual([true]);
      expect(JSON.stringify(reports)).not.toContain(TOKEN);
    }
  );

  it.runIf(unix)('fails with what the CLI said when the code does not sign in', async () => {
    const binary = await fakeClaude();
    const { deps, kept } = harness({ binaryPath: async () => binary, code: 'wrong' });
    const result = await signInWithBrowser('op-1', 'claude', deps);
    expect(result).toMatchObject({ outcome: 'failed', error: { code: 'provider_login_missing' } });
    expect(JSON.stringify(result)).toContain('OAuth error: invalid code');
    expect(kept).toEqual([]);
  });

  it.runIf(unix)('stops the sign-in when Switch cancels the operation', async () => {
    const binary = await fakeClaude();
    const cancelled = new ControllerApiError(410, 'cancelled', 'cancelled', false, null);
    const { deps, kept } = harness({
      binaryPath: async () => binary,
      client: {
        operationProgress: async () => {
          throw cancelled;
        },
        keepBrowserLogin: async () => {},
      },
    });
    await expect(signInWithBrowser('op-1', 'claude', deps)).rejects.toBe(cancelled);
    expect(kept).toEqual([]);
  });

  it.runIf(unix)(
    'succeeds as soon as a CLI that keeps its own login says it signed in, and checks it behind',
    async () => {
      const path = join(dir, 'agent');
      await writeFile(
        path,
        '#!/bin/sh\necho "Open a browser and navigate to this link: https://cursor.com/loginDeepControl?uuid=u"\nsleep 0.2\n'
      );
      await chmod(path, 0o755);
      let release: () => void = () => {};
      const checkHeld = new Promise<void>((resolve) => (release = resolve));
      const marked: string[] = [];
      const { deps, reports, takenUp, verified, behind } = harness({
        binaryPath: async () => path,
        signedInByItsCli: async (provider) => {
          marked.push(provider);
          return signedIn;
        },
      });
      const checking = deps.checkBehind;
      deps.checkBehind = async (provider) => {
        await checkHeld;
        return checking(provider);
      };
      // Resolves while the check is still held: nobody waits for it.
      expect(await signInWithBrowser('op-1', 'cursor', deps)).toEqual({
        outcome: 'succeeded',
        output: { provider: signedIn },
      });
      expect(marked).toEqual(['cursor']);
      expect(reports.map((report) => report.message)).not.toContain(CHECKING_MESSAGE);
      release();
      // Through `checkBehind`, which the controller runs outside its queue.
      await vi.waitFor(() => expect(behind).toEqual(['cursor']));
      expect(takenUp).toEqual(['cursor']);
      expect(verified).toEqual([false]);
    },
    SLOW
  );

  it.runIf(unix)(
    'leaves a CLI that keeps its own login signed in here, sealing nothing, and checks it',
    async () => {
      const path = join(dir, 'agent');
      await writeFile(
        path,
        '#!/bin/sh\necho "Open a browser and navigate to this link: https://cursor.com/loginDeepControl?uuid=u"\nsleep 0.2\n'
      );
      await chmod(path, 0o755);
      const { deps, reports, kept, takenUp, verified } = harness({ binaryPath: async () => path });
      expect(await signInWithBrowser('op-1', 'cursor', deps)).toEqual({
        outcome: 'succeeded',
        output: { provider: signedIn },
      });
      expect(reports).toContainEqual({
        message: 'Waiting for the sign-in to finish',
        sign_in: { url: 'https://cursor.com/loginDeepControl?uuid=u', needs_code: false },
      });
      // Off a box nothing asks a proxy, so nothing waits for one.
      expect(reports.map((report) => report.message)).not.toContain(PROXY_WAIT_MESSAGE);
      expect(kept).toEqual([]);
      expect(takenUp).toEqual(['cursor']);
      // A login Cursor keeps itself is proven by its own check: no test prompt.
      expect(verified).toEqual([false]);
      expect(reports.map((report) => report.message)).toContain(CHECKING_MESSAGE);
    }
  );

  it.runIf(unix)(
    'on a box, puts a Cursor login’s files where its agents read them, sealing nothing, and checks it',
    async () => {
      const path = join(dir, 'agent');
      await writeFile(
        path,
        [
          '#!/bin/sh',
          // Every spelling carries the controller's login; NO_PROXY is left as the box sets it.
          ...[
            'HTTPS_PROXY',
            'https_proxy',
            'HTTP_PROXY',
            'http_proxy',
            'ALL_PROXY',
            'all_proxy',
          ].map(
            (name) =>
              `[ "$${name}" = http://ctl@proxy:3128 ] || { echo "${name} has no login"; exit 2; }`
          ),
          '[ "$NO_PROXY" = localhost,127.0.0.1 ] || { echo "NO_PROXY changed"; exit 2; }',
          'echo "Open a browser and navigate to this link: https://cursor.com/loginDeepControl?uuid=u"',
          'mkdir -p "$HOME/.config/cursor"',
          'printf \'{"accessToken":"at"}\' > "$HOME/.config/cursor/auth.json"',
          '',
        ].join('\n')
      );
      await chmod(path, 0o755);
      const placed: [string, Record<string, string>][] = [];
      const { deps, kept, takenUp } = harness({
        binaryPath: async () => path,
        box: {
          env: signInProxyEnv('http://ctl@proxy:3128'),
          keepLogin: async (provider, files) => void placed.push([provider, files]),
          proxy: proxyAnswering(200).proxy,
        },
      });
      // A split box's controller: the plain proxy URL, which squid refuses, in every spelling.
      const boxEnv: Record<string, string> = { NO_PROXY: 'localhost,127.0.0.1' };
      for (const name of ['HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy'])
        boxEnv[name] = 'http://proxy:3128';
      const saved = Object.keys(boxEnv).map((name) => [name, process.env[name]] as const);
      Object.assign(process.env, boxEnv);
      try {
        expect(await signInWithBrowser('op-1', 'cursor', deps)).toEqual({
          outcome: 'succeeded',
          output: { provider: signedIn },
        });
      } finally {
        for (const [name, value] of saved)
          if (value === undefined) delete process.env[name];
          else process.env[name] = value;
      }
      expect(placed).toEqual([['cursor', { '.config/cursor/auth.json': '{"accessToken":"at"}' }]]);
      expect(kept).toEqual([]);
      expect(takenUp).toEqual(['cursor']);
    }
  );

  it.runIf(unix)(
    'fails with what the provider’s own check said when a kept login does not sign in',
    async () => {
      const path = join(dir, 'agent');
      await writeFile(
        path,
        '#!/bin/sh\necho "Open a browser and navigate to this link: https://cursor.com/loginDeepControl?uuid=u"\nmkdir -p "$HOME/.config/cursor"\necho "{}" > "$HOME/.config/cursor/auth.json"\n'
      );
      await chmod(path, 0o755);
      const { deps } = harness({
        binaryPath: async () => path,
        box: { env: {}, keepLogin: async () => {}, proxy: proxyAnswering(200).proxy },
        takeUpLogin: async () => ({
          status: {
            ...signedIn,
            provider: 'cursor',
            auth: 'unknown',
            auth_source: null,
            auth_problem: 'Could not verify authentication. Check provider setup and try again.',
          },
          problem: null,
        }),
      });
      expect(await signInWithBrowser('op-1', 'cursor', deps)).toEqual({
        outcome: 'failed',
        error: {
          code: 'provider_login_missing',
          message: 'Could not verify authentication. Check provider setup and try again.',
        },
      });
    }
  );

  it.runIf(unix)('fails, saying why, when the box could not keep the login', async () => {
    const path = join(dir, 'agent');
    await writeFile(
      path,
      '#!/bin/sh\necho "Open a browser and navigate to this link: https://cursor.com/loginDeepControl?uuid=u"\nmkdir -p "$HOME/.config/cursor"\necho "{}" > "$HOME/.config/cursor/auth.json"\n'
    );
    await chmod(path, 0o755);
    const { deps, takenUp } = harness({
      binaryPath: async () => path,
      box: {
        env: {},
        keepLogin: async () => {
          throw new Error('The agents container did not take the cursor login (launcher_lost).');
        },
        proxy: proxyAnswering(200).proxy,
      },
    });
    expect(await signInWithBrowser('op-1', 'cursor', deps)).toEqual({
      outcome: 'failed',
      error: {
        code: 'provider_login_missing',
        message:
          'Signed in, but the cursor login could not be kept on this machine: The agents container did not take the cursor login (launcher_lost).',
      },
    });
    expect(takenUp).toEqual([]);
  });

  it.runIf(unix)(
    'on a box, waits while its proxy refuses the login, saying so, then signs in',
    async () => {
      const path = join(dir, 'agent');
      await writeFile(
        path,
        '#!/bin/sh\necho "Open a browser and navigate to this link: https://cursor.com/loginDeepControl?uuid=u"\nmkdir -p "$HOME/.config/cursor"\necho "{}" > "$HOME/.config/cursor/auth.json"\n'
      );
      await chmod(path, 0o755);
      const { asked, proxy } = proxyAnswering(407, 403, 200);
      const { deps, reports, takenUp } = harness({
        binaryPath: async () => path,
        box: { env: {}, keepLogin: async () => {}, proxy },
      });
      expect(await signInWithBrowser('op-1', 'cursor', deps)).toEqual({
        outcome: 'succeeded',
        output: { provider: signedIn },
      });
      expect(asked).toEqual(['cursor', 'cursor', 'cursor']);
      expect(reports.slice(0, 2)).toEqual([
        { message: PROXY_WAIT_MESSAGE },
        { message: PROXY_WAIT_MESSAGE },
      ]);
      expect(takenUp).toEqual(['cursor']);
    }
  );

  it.runIf(unix)(
    'on a box, gives Copilot the token its device sign-in ends with, sealed, and keeps no file',
    async () => {
      const path = join(dir, 'copilot');
      await writeFile(
        path,
        [
          '#!/bin/sh',
          '[ "$*" = "login --device-code" ] || { echo "bad args: $*"; exit 2; }',
          '[ "$HTTPS_PROXY" = http://ctl@proxy:3128 ] || { echo "HTTPS_PROXY has no login"; exit 2; }',
          'grep -q \'"storeTokenPlaintext":true\' "$COPILOT_HOME/settings.json" || exit 2',
          'echo "To authenticate, visit https://github.com/login/device and enter code ABCD-1234"',
          'sleep 0.2',
          'cat > "$COPILOT_HOME/config.json" <<JSON',
          '{"authTokens":{"https://github.com:octocat":{"token":"token-placeholder"}},',
          '"lastLoggedInUser":{"host":"https://github.com","login":"octocat"}}',
          'JSON',
          'echo "Signed in successfully as octocat."',
          '',
        ].join('\n')
      );
      await chmod(path, 0o755);
      const placed: string[] = [];
      const { asked, proxy } = proxyAnswering(200);
      const { deps, kept, takenUp, verified, keys, reports } = harness({
        binaryPath: async () => path,
        box: {
          env: signInProxyEnv('http://ctl@proxy:3128'),
          keepLogin: async (provider) => void placed.push(provider),
          proxy,
        },
        takeUpLogin: async (provider, options) => {
          takenUp.push(provider);
          verified.push(options.verify);
          return { status: { ...signedIn, provider: 'copilot' }, problem: null };
        },
      });
      expect(await signInWithBrowser('op-1', 'copilot', deps)).toEqual({
        outcome: 'succeeded',
        output: { provider: { ...signedIn, provider: 'copilot' } },
      });
      expect(asked).toEqual(['copilot']);
      expect(reports.some((report) => report.sign_in?.user_code === 'ABCD-1234')).toBe(true);
      // Given like a pasted token, kept in the agents' environment: no file on the box.
      expect(placed).toEqual([]);
      expect(kept).toHaveLength(1);
      expect(
        openProviderLogin({
          keys,
          controllerId: 'controller-1',
          provider: 'copilot',
          sealed: kept[0]!,
        })
      ).toEqual({ kind: 'api-key', credential: 'token-placeholder' });
      expect(takenUp).toEqual(['copilot']);
      expect(verified).toEqual([true]);
    }
  );

  describe('on a box whose proxy does not let the login out', () => {
    afterEach(() => {
      vi.useRealTimers();
    });

    it('fails, saying to try again, when the proxy still refuses the login after the wait', async () => {
      vi.useFakeTimers();
      const { asked, proxy } = proxyAnswering(407);
      const { deps, reports, takenUp } = harness({
        binaryPath: async () => '/never/started/codex',
        box: {
          env: {},
          keepLogin: async () => {},
          proxy: {
            ...proxy,
            retryEveryMs: SIGN_IN_PROXY_RETRY_MS,
            waitAtMostMs: SIGN_IN_PROXY_WAIT_MS,
          },
        },
      });
      const result = signInWithBrowser('op-1', 'codex', deps);
      await vi.advanceTimersByTimeAsync(SIGN_IN_PROXY_WAIT_MS - SIGN_IN_PROXY_RETRY_MS);
      expect(takenUp).toEqual([]);
      await vi.advanceTimersByTimeAsync(2 * SIGN_IN_PROXY_RETRY_MS);
      expect(await result).toEqual({
        outcome: 'failed',
        error: {
          code: 'machine_starting',
          message: "The box's network didn't accept its login after 2 minutes. Try again shortly.",
        },
      });
      expect(asked).toHaveLength(SIGN_IN_PROXY_WAIT_MS / SIGN_IN_PROXY_RETRY_MS + 1);
      expect(new Set(reports.map((report) => report.message))).toEqual(
        new Set([PROXY_WAIT_MESSAGE])
      );
      expect(takenUp).toEqual([]);
    });

    it('fails, naming the refusal, when the proxy still refuses the host after the wait', async () => {
      vi.useFakeTimers();
      const { asked, proxy } = proxyAnswering(403);
      const { deps, reports, takenUp } = harness({
        binaryPath: async () => '/never/started/claude',
        box: {
          env: {},
          keepLogin: async () => {},
          proxy: {
            ...proxy,
            retryEveryMs: SIGN_IN_PROXY_RETRY_MS,
            waitAtMostMs: SIGN_IN_PROXY_WAIT_MS,
          },
        },
      });
      const result = signInWithBrowser('op-1', 'claude', deps);
      await vi.advanceTimersByTimeAsync(SIGN_IN_PROXY_WAIT_MS + SIGN_IN_PROXY_RETRY_MS);
      expect(await result).toEqual({
        outcome: 'failed',
        error: {
          code: 'internal',
          message: "Switch Cloud's network proxy refused the way to claude's sign-in (403).",
        },
      });
      expect(asked).toHaveLength(SIGN_IN_PROXY_WAIT_MS / SIGN_IN_PROXY_RETRY_MS + 1);
      expect(new Set(reports.map((report) => report.message))).toEqual(
        new Set([PROXY_WAIT_MESSAGE])
      );
      expect(takenUp).toEqual([]);
    });

    it('fails at once on any other refusal, or when the proxy cannot be reached', async () => {
      const refused = proxyAnswering(503);
      const { deps, reports } = harness({
        binaryPath: async () => '/never/started/claude',
        box: { env: {}, keepLogin: async () => {}, proxy: refused.proxy },
      });
      expect(await signInWithBrowser('op-1', 'claude', deps)).toEqual({
        outcome: 'failed',
        error: {
          code: 'internal',
          message: "Switch Cloud's network proxy refused the way to claude's sign-in (503).",
        },
      });
      expect(refused.asked).toEqual(['claude']);

      const unreachable = harness({
        binaryPath: async () => '/never/started/claude',
        box: {
          env: {},
          keepLogin: async () => {},
          proxy: {
            ...refused.proxy,
            answer: async () => {
              throw new Error('could not reach the proxy at proxy:3128');
            },
          },
        },
      });
      expect(await signInWithBrowser('op-1', 'claude', unreachable.deps)).toEqual({
        outcome: 'failed',
        error: {
          code: 'internal',
          message:
            'Switch Cloud could not reach its network proxy to sign claude in: could not reach the proxy at proxy:3128',
        },
      });
      expect([...reports, ...unreachable.reports]).toEqual([]);
    });
  });

  it.runIf(unix)(
    "signs Pi in to ChatGPT on a box with Codex's sign-in, keeping it sealed as Pi's",
    async () => {
      const codex = join(dir, 'codex');
      await writeFile(
        codex,
        `#!/bin/sh
printf 'Open this link\\n   https://auth.openai.com/codex/device\\n'
printf '2. Enter this one-time code\\n   ABCD-EFGHI\\n'
sleep 0.2
printf '{"tokens":{"id_token":"x"}}' > "$CODEX_HOME/auth.json"
`
      );
      await chmod(codex, 0o755);
      const asked: string[] = [];
      const { proxy } = proxyAnswering(200);
      const { deps, kept, takenUp, keys } = harness({
        binaryPath: async (provider) => {
          asked.push(provider);
          return provider === 'codex' ? codex : null;
        },
        box: { env: {}, keepLogin: async () => {}, proxy },
      });
      expect(await signInWithBrowser('op-1', 'pi', deps)).toMatchObject({ outcome: 'succeeded' });
      expect(asked).toEqual(['codex']);
      expect(
        openProviderLogin({ keys, controllerId: 'controller-1', provider: 'pi', sealed: kept[0]! })
      ).toEqual({ kind: 'auth-json', credential: '{"tokens":{"id_token":"x"}}' });
      expect(takenUp).toEqual(['pi']);
    }
  );

  it("refuses Pi's and Cline's ChatGPT sign-in off a box, running nothing", async () => {
    const asked: string[] = [];
    for (const provider of ['pi', 'cline'] as const) {
      const { deps } = harness({
        binaryPath: async (name) => {
          asked.push(name);
          return '/bin/false';
        },
      });
      expect(await signInWithBrowser('op-1', provider, deps)).toMatchObject({
        error: { code: 'operation_unsupported', message: expect.stringContaining('Switch Cloud') },
      });
    }
    expect(asked).toEqual([]);
  });

  it('refuses without a key to keep the login with, or without the CLI', async () => {
    expect(await signInWithBrowser('op-1', 'codex', harness({ keys: null }).deps)).toMatchObject({
      error: { code: 'operation_unsupported' },
    });
    expect(await signInWithBrowser('op-1', 'codex', harness().deps)).toMatchObject({
      error: { code: 'provider_not_installed' },
    });
  });
});
