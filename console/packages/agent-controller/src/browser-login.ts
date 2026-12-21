import {
  PROVIDER_RUNTIMES,
  type SealingKeyPair,
  sealProviderLogin,
} from '@switch-console/agent-providers';
import {
  browserSignInCli,
  type BrowserSignInProvider,
  type KiroSignIn,
  type SignInPage,
  startBrowserSignIn,
} from '@switch-console/plugins/browser-sign-in';
import { ControllerApiError, type ControllerClient, isRevoked } from './api';
import { errorMessage, type Logger } from './log';
import type { OperationProgress, OperationResult, ProviderStatus } from './schemas';

/** How long a person has to finish a browser sign-in. */
export const BROWSER_SIGN_IN_TIMEOUT_MS = 10 * 60_000;
/** How often the sign-in reports to Switch, renewing its lease and asking for a code sent. */
export const BROWSER_SIGN_IN_PROGRESS_MS = 2_000;

export type BrowserLoginDeps = {
  client: Pick<ControllerClient, 'operationProgress' | 'keepBrowserLogin'>;
  /** This machine's sealing keys; null for a controller that keeps none across starts. */
  keys: SealingKeyPair | null;
  controllerId: string;
  binaryPath: (provider: BrowserSignInProvider) => Promise<string | null>;
  /**
   * Takes up the login given to the machine for the provider now, as a
   * `sealed` one is. `verify` also tries it with a test prompt; without it, the
   * provider's own sign-in check is the whole answer.
   */
  takeUpLogin: (
    provider: BrowserSignInProvider,
    options: { verify: boolean }
  ) => Promise<{ status: ProviderStatus; problem: { code: string; message: string } | null }>;
  /**
   * Records the provider as signed in on its own login, as its CLI just said,
   * and reports it at once; null when it can't (the provider was never
   * located here), and the sign-in then waits for `takeUpLogin` instead.
   */
  signedInByItsCli: (provider: BrowserSignInProvider) => Promise<ProviderStatus | null>;
  /**
   * The check that runs behind a sign-in `signedInByItsCli` let succeed: as
   * `takeUpLogin` without a test prompt, but never in the controller's queue,
   * where its most-of-a-minute on a box would hold up starting the agent
   * made on that login.
   */
  checkBehind: (
    provider: BrowserSignInProvider
  ) => Promise<{ status: ProviderStatus; problem: { code: string; message: string } | null }>;
  signal: AbortSignal;
  timeoutMs: number;
  progressEveryMs: number;
  log: Logger;
  /** Kiro: which account the person chose to sign in with (`params.kiro`); its default without. */
  kiro?: KiroSignIn;
  /**
   * A box (`BoxController.browserSignIn`): the CLI's own variables, and where
   * Cursor's and Antigravity's login files go, as the box's agents read them
   * from another home than the controller's. Absent elsewhere: those two keep
   * their login on the machine itself.
   */
  box?: {
    env: Record<string, string>;
    keepLogin: (provider: BrowserSignInProvider, files: Record<string, string>) => Promise<void>;
    /**
     * The egress proxy the CLI goes out through: `answer` is its status for a
     * tunnel to the provider's sign-in host with the CLI's login (null with no
     * proxy to ask). A new box's proxy refuses that login (407), then the
     * host (403), for a while after start, so the sign-in waits for it rather
     * than fail in the CLI.
     */
    proxy: {
      answer: (provider: BrowserSignInProvider) => Promise<number | null>;
      retryEveryMs: number;
      waitAtMostMs: number;
    };
  };
};

/** The progress a box's sign-in reports while its proxy still refuses the login. */
export const PROXY_WAIT_MESSAGE = 'Switch Cloud is still getting its network ready';
/** The progress before the CLI names its page: Cursor's takes about 20 s to. */
export const STARTING_MESSAGE = 'Starting the sign-in; its page can take up to half a minute';
/** The progress once the CLI has its login, while it is checked. */
export const CHECKING_MESSAGE = 'Signed in, checking it';

function failed(code: string, message: string): OperationResult {
  return { outcome: 'failed', error: { code, message } };
}

function progressOf(page: SignInPage | null, codeTaken: boolean): OperationProgress {
  if (!page) return { message: STARTING_MESSAGE };
  const needsCode = page.needsCode && !codeTaken;
  return {
    message: needsCode
      ? 'Waiting for the code the sign-in page shows'
      : codeTaken
        ? 'Checking the code'
        : 'Waiting for the sign-in to finish',
    sign_in: {
      url: page.url,
      ...(page.userCode ? { user_code: page.userCode } : {}),
      needs_code: needsCode,
    },
  };
}

/** Switch no longer lets this controller work on the operation: cancelled, expired or gone. */
function lost(error: unknown): boolean {
  return error instanceof ControllerApiError && [404, 409, 410].includes(error.status);
}

/**
 * Waits, on a box, for its egress proxy to let the sign-in's login out:
 * null once it does, else why the sign-in can't start. Two answers are waited
 * out, reported as the operation's progress: a refused login (407), and a
 * refused host (403), which a new box also gets for a few seconds, as the
 * proxy takes its login before its list of hosts. A host still refused when
 * the wait ends is not on the list. Any other answer fails at once. Proxy
 * credentials never reach a message here.
 */
async function proxyProblem(
  operationId: string,
  provider: BrowserSignInProvider,
  proxy: NonNullable<BrowserLoginDeps['box']>['proxy'],
  deps: BrowserLoginDeps
): Promise<OperationResult | null> {
  const giveUpAt = Date.now() + proxy.waitAtMostMs;
  for (;;) {
    let status: number | null;
    try {
      status = await proxy.answer(provider);
    } catch (error) {
      return failed(
        'internal',
        `Switch Cloud could not reach its network proxy to sign ${provider} in: ${errorMessage(error)}`
      );
    }
    if (status === null || status === 200) return null;
    const refusedHost = failed(
      'internal',
      `Switch Cloud's network proxy refused the way to ${provider}'s sign-in (${status}).`
    );
    if (status !== 407 && status !== 403) return refusedHost;
    if (Date.now() >= giveUpAt) {
      deps.log.warn('The box’s proxy still refuses the sign-in; giving up the browser sign-in', {
        operationId,
        provider,
        status,
      });
      if (status === 403) return refusedHost;
      return failed(
        'machine_starting',
        `The box's network didn't accept its login after ${Math.round(proxy.waitAtMostMs / 60_000)} minutes. Try again shortly.`
      );
    }
    deps.log.info('The box’s proxy refuses the sign-in for now; waiting to sign in', {
      operationId,
      provider,
      status,
    });
    try {
      await deps.client.operationProgress(operationId, { message: PROXY_WAIT_MESSAGE });
    } catch (error) {
      if (isRevoked(error) || lost(error)) throw error;
      deps.log.warn('Could not report a browser sign-in’s progress', {
        operationId,
        error: errorMessage(error),
      });
    }
    await new Promise((resolve) => setTimeout(resolve, proxy.retryEveryMs));
    if (deps.signal.aborted) return failed('internal', 'The controller is stopping.');
  }
}

/**
 * A `provider.login` operation with `method: "browser"`: runs the provider's
 * own sign-in here, reporting its page as the operation's progress for the
 * person signing in from a browser elsewhere, and typing in the code they
 * send back. The login it ends with is sealed to this machine's own key and
 * kept by Switch as a login given to the machine, then taken up exactly as a
 * pasted one is, so it outlives this controller and is withdrawn the same way.
 * A CLI that keeps its login on the machine itself (Cursor, Antigravity) has
 * nothing to seal: the machine is then signed in as by hand, and checked. On
 * a box its login files are put where the box's agents read them instead.
 */
export async function signInWithBrowser(
  operationId: string,
  provider: BrowserSignInProvider,
  deps: BrowserLoginDeps
): Promise<OperationResult> {
  const keys = deps.keys;
  if (!keys)
    return failed(
      'operation_unsupported',
      'This controller keeps no key across starts (its credential is handed over), so a login made here could not be kept. Sign in on the machine itself.'
    );
  // Pi's and Cline's ChatGPT sign-in is fronted by a box's provider gateway alone.
  const runtime = PROVIDER_RUNTIMES.find((each) => each.id === provider);
  if (!deps.box && runtime?.browserSignIn?.cloudOnly)
    return failed(
      'operation_unsupported',
      `This machine doesn't sign ${provider} in through a browser: only Switch Cloud does. Give it a key instead.`
    );
  // The CLI whose sign-in it runs: Codex's, for Pi's and Cline's ChatGPT sign-in.
  const cli = browserSignInCli(provider);
  const binaryPath = await deps.binaryPath(cli);
  if (!binaryPath)
    return failed('provider_not_installed', `${cli} is not installed on this machine.`);
  if (deps.box) {
    const problem = await proxyProblem(operationId, provider, deps.box.proxy, deps);
    if (problem) return problem;
  }

  const signIn = startBrowserSignIn({
    provider,
    binaryPath,
    timeoutMs: deps.timeoutMs,
    signal: deps.signal,
    onPage: () => {},
    ...(deps.box ? { keepLoginFiles: true, env: deps.box.env } : {}),
    ...(deps.kiro ? { kiro: deps.kiro } : {}),
  });
  let ended = false;
  const settled = signIn.done.then(
    () => {
      ended = true;
    },
    () => {
      ended = true;
    }
  );
  deps.log.info('Started a browser sign-in', { operationId, provider });
  let codeTaken = false;
  while (!ended) {
    try {
      const sent = await deps.client.operationProgress(
        operationId,
        progressOf(signIn.page(), codeTaken)
      );
      if (sent && !codeTaken) {
        codeTaken = true;
        try {
          signIn.enterCode(sent.code);
          deps.log.info('Typed in the code sent for a browser sign-in', { operationId, provider });
        } catch (error) {
          deps.log.warn('Could not type in the code sent for a browser sign-in', {
            operationId,
            error: errorMessage(error),
          });
        }
      }
    } catch (error) {
      if (isRevoked(error) || lost(error)) {
        signIn.cancel('The sign-in was cancelled.');
        await settled;
        throw error;
      }
      // Its lease outlasts a few missed reports; the sign-in carries on.
      deps.log.warn('Could not report a browser sign-in’s progress', {
        operationId,
        error: errorMessage(error),
      });
    }
    await Promise.race([
      new Promise((resolve) => setTimeout(resolve, deps.progressEveryMs)),
      settled,
    ]);
  }

  let login;
  try {
    login = await signIn.done;
  } catch (error) {
    deps.log.warn('A browser sign-in ended without a login', {
      operationId,
      provider,
      error: errorMessage(error),
    });
    return failed('provider_login_missing', errorMessage(error));
  }
  if (login.kind === 'login-files') {
    try {
      await deps.box!.keepLogin(provider, login.files);
    } catch (error) {
      deps.log.warn('Could not keep the login a browser sign-in ended with on this box', {
        operationId,
        provider,
        error: errorMessage(error),
      });
      return failed(
        'provider_login_missing',
        `Signed in, but the ${provider} login could not be kept on this machine: ${errorMessage(error)}`
      );
    }
    deps.log.info('Kept the login a browser sign-in ended with where agents read it', {
      operationId,
      provider,
    });
  } else if (login.kind === 'kept-on-machine') {
    deps.log.info('A browser sign-in left the provider signed in on this machine', {
      operationId,
      provider,
    });
  } else {
    await deps.client.keepBrowserLogin(
      operationId,
      sealProviderLogin({
        publicKey: keys.publicKey,
        controllerId: deps.controllerId,
        provider,
        login,
      })
    );
    deps.log.info('Kept the login a browser sign-in ended with', { operationId, provider });
  }
  // A login the CLI keeps itself (Cursor, Antigravity) is in place the moment
  // the CLI says it signed in. Its check (`agent about` in the agents'
  // sandbox) takes most of a minute on a box, so the sign-in succeeds now and
  // the check runs behind it; if it disagrees, the provider's status says so.
  const kept = login.kind === 'login-files' || login.kind === 'kept-on-machine';
  if (kept) {
    const status = await deps.signedInByItsCli(provider);
    if (status) {
      void deps.checkBehind(provider).then(
        ({ status: checked, problem }) => {
          if (checked.auth !== 'ok')
            deps.log.warn('A browser sign-in’s login did not pass its check afterwards', {
              operationId,
              provider,
              code: problem?.code ?? checked.reason ?? null,
            });
        },
        (error: unknown) =>
          deps.log.warn('Could not check a browser sign-in’s login afterwards', {
            operationId,
            provider,
            error: errorMessage(error),
          })
      );
      return { outcome: 'succeeded', output: { provider: status } };
    }
  }
  try {
    await deps.client.operationProgress(operationId, { message: CHECKING_MESSAGE });
  } catch (error) {
    deps.log.warn('Could not report a browser sign-in’s progress', {
      operationId,
      error: errorMessage(error),
    });
  }
  // A login the CLI keeps itself is proven by its own sign-in check, which
  // names the account: a test prompt on top only adds round trips.
  const { status, problem } = await deps.takeUpLogin(provider, { verify: !kept });
  if (status.auth === 'ok') return { outcome: 'succeeded', output: { provider: status } };
  return failed(
    problem?.code ?? status.reason ?? 'provider_login_missing',
    problem?.message ??
      status.auth_problem ??
      `${provider} does not sign in with the login the sign-in ended with.`
  );
}
