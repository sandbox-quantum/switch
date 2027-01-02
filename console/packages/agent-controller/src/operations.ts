import {
  type BrowserSignInProvider,
  isBrowserSignInProvider,
  type KiroSignIn,
} from '@switch-console/plugins/browser-sign-in';
import { z } from 'zod';
import { ControllerApiError, type ControllerClient, isRevoked } from './api';
import { errorMessage, type Logger } from './log';
import {
  type AgentAssignment,
  type Assignment,
  isProvider,
  type Operation,
  type OperationResult,
  type Provider,
  type ProviderStatus,
} from './schemas';
import { loginRejected } from './status';

export type OperationDeps = {
  client: Pick<ControllerClient, 'pendingOperations' | 'claimOperation' | 'operationResult'>;
  /** The assignment as last pulled. */
  assignment: () => Assignment | null;
  /** Restarts the agent at its assigned revision; resolves with why it could not, or null. */
  restartAgent: (entry: AgentAssignment) => Promise<{ reason: string; detail: string } | null>;
  /** Checks the provider now and sends a status report carrying the result. */
  recheckProvider: (provider: Provider) => Promise<ProviderStatus>;
  /**
   * Takes up the login Switch gave the machine for the provider now, as a
   * recheck does, and says why it is not used when it is not.
   */
  takeUpLogin: (
    provider: Provider
  ) => Promise<{ status: ProviderStatus; problem: { code: string; message: string } | null }>;
  /**
   * Checks a login sent only to be checked (`provider.check_login`), keeping
   * nothing of it: the verdict, or why it could not be checked.
   */
  checkLogin?: (
    provider: Provider,
    sealed: unknown
  ) => Promise<
    | { verdict: 'ok' | 'rejected' | 'unsubscribed' | 'no_model' | 'unreachable' }
    | { problem: { code: string; message: string } }
  >;
  /**
   * Signs the provider in through a browser for someone elsewhere, keeps the
   * login it ends with as one given to the machine and takes it up
   * (`signInWithBrowser`); resolves with the operation's result.
   */
  signInWithBrowser: (
    operationId: string,
    provider: BrowserSignInProvider,
    options: { kiro?: KiroSignIn }
  ) => Promise<OperationResult>;
  /**
   * Signs the provider out where this machine keeps its login itself (a box's
   * Cursor or Antigravity sign-in), then checks it again: its status, or why
   * it couldn't sign out. Absent where the controller keeps no such login.
   */
  signOut?: (
    provider: Provider
  ) => Promise<{ status: ProviderStatus } | { problem: { code: string; message: string } }>;
  /**
   * Arranges for this controller to end, once the running operations are
   * reported, for whatever runs it to start it again; resolves with why it
   * cannot (nothing would start it again), or null.
   */
  restartController: () => { reason: string; detail: string } | null;
  /**
   * Whether this controller offers the provider now: on a box, a flagged one
   * only where its server's flags offer it (`offeredOnBox`). A provider
   * operation naming one it doesn't offer is refused like an unknown
   * provider, and runs nothing. Absent: every registered provider.
   */
  offered?: (provider: Provider) => boolean;
  /**
   * Box mode: the box's model logins (`model:<model provider>`), which
   * `provider.login`, `provider.recheck` and `provider.check_login` name in
   * place of a provider. `takeUp`: one was given or replaced, so every
   * provider that signs in with it takes up its new revision; `recheck`: one
   * was removed, so the providers using it move off it at once, or is to be
   * checked again, and is tried for real; `check`: one sent only to be
   * checked. Absent: refused as
   * unsupported.
   */
  modelLogins?: {
    takeUp: (id: string) => Promise<OperationResult>;
    recheck: (id: string) => Promise<OperationResult>;
    check: (
      id: string,
      sealed: unknown
    ) => Promise<
      | { verdict: 'ok' | 'rejected' | 'unsubscribed' | 'no_model' | 'unreachable' }
      | { problem: { code: string; message: string } }
    >;
  };
  log: Logger;
};

/** The provider operations that may name a box model login in place of a provider. */
const MODEL_LOGIN_OPERATIONS: readonly string[] = [
  'provider.login',
  'provider.recheck',
  'provider.check_login',
];

/** Whether `provider` names a box model login (`model:<model provider>`) rather than a provider. */
function namesModelLogin(provider: unknown): provider is string {
  return typeof provider === 'string' && provider.startsWith('model:');
}

/** A provider operation that names a box model login, run by the box (`OperationDeps.modelLogins`). */
async function modelLoginOperation(
  operation: Operation,
  id: string,
  deps: OperationDeps
): Promise<OperationResult> {
  const logins = deps.modelLogins;
  if (!logins)
    return failed(
      'operation_unsupported',
      'This controller takes no box model logins. Update it, or give the model key to a provider instead.'
    );
  if (operation.kind === 'provider.recheck') return logins.recheck(id);
  if (operation.kind === 'provider.login') {
    if (operation.params.method !== 'sealed')
      return failed(
        'operation_unsupported',
        `A box model login is taken up only sealed to this controller (method "sealed"), not ${JSON.stringify(operation.params.method)}.`
      );
    return logins.takeUp(id);
  }
  const { sealed } = operation.params;
  if (sealed === undefined)
    return failed('validation_error', `provider.check_login names no sealed ${id} login.`);
  const checked = await logins.check(id, sealed);
  if ('problem' in checked) return failed(checked.problem.code, checked.problem.message);
  if (checked.verdict === 'ok') return { outcome: 'succeeded', output: { verdict: 'ok' } };
  if (checked.verdict === 'unreachable')
    return failed(
      'login_not_checked',
      `Couldn't reach the model provider to check this ${id} login.`
    );
  return failed('login_rejected', `The model provider didn't accept this ${id} login.`);
}

/** Whether `provider` names a provider this controller runs and offers now. */
function runs(provider: unknown, deps: OperationDeps): provider is Provider {
  return (
    typeof provider === 'string' &&
    isProvider(provider) &&
    (deps.offered === undefined || deps.offered(provider))
  );
}

function failed(code: string, message: string): OperationResult {
  return { outcome: 'failed', error: { code, message } };
}

/**
 * Runs one claimed operation: `agent.restart`, `controller.restart`,
 * `provider.recheck`, `provider.login` with `method: "sealed"` or
 * `"browser"`, `provider.check_login` and `provider.sign_out`; anything else
 * is refused.
 */
export async function executeOperation(
  operation: Operation,
  deps: OperationDeps
): Promise<OperationResult> {
  if (MODEL_LOGIN_OPERATIONS.includes(operation.kind) && namesModelLogin(operation.params.provider))
    return modelLoginOperation(operation, operation.params.provider, deps);
  switch (operation.kind) {
    case 'agent.restart': {
      if (!operation.agent_id) return failed('validation_error', 'agent.restart names no agent.');
      const entry = deps
        .assignment()
        ?.agents.find((agent) => agent.agent_id === operation.agent_id);
      if (!entry)
        return failed(
          'not_assigned',
          `Agent ${operation.agent_id} is not assigned to this controller.`
        );
      if (entry.desired_state !== 'running')
        return failed(
          'validation_error',
          `Agent ${operation.agent_id} is assigned as ${entry.desired_state}; only a running agent is restarted.`
        );
      const failure = await deps.restartAgent(entry);
      if (failure) return failed(failure.reason, failure.detail);
      return { outcome: 'succeeded' };
    }
    case 'controller.restart': {
      const failure = deps.restartController();
      if (failure) return failed(failure.reason, failure.detail);
      return { outcome: 'succeeded' };
    }
    case 'provider.recheck': {
      const provider = operation.params.provider;
      if (!runs(provider, deps))
        return failed(
          'validation_error',
          `provider.recheck needs params.provider set to a provider this controller runs; got ${JSON.stringify(provider)}.`
        );
      const status = await deps.recheckProvider(provider);
      return { outcome: 'succeeded', output: { provider: status } };
    }
    case 'provider.login': {
      const { provider, method } = operation.params;
      if (!runs(provider, deps))
        return failed(
          'validation_error',
          `provider.login needs params.provider set to a provider this controller runs; got ${JSON.stringify(provider)}.`
        );
      if (method === 'browser') {
        if (!isBrowserSignInProvider(provider))
          return failed(
            'operation_unsupported',
            `This controller does not sign ${provider} in through a browser. Give it a key instead, or update the controller.`
          );
        const kiro = kiroSignInOf(provider === 'kiro' ? operation.params.kiro : undefined);
        if ('problem' in kiro) return failed('validation_error', kiro.problem);
        return deps.signInWithBrowser(operation.id, provider, kiro);
      }
      if (method !== 'sealed')
        return failed(
          'operation_unsupported',
          `This controller takes up only logins sealed to it (method "sealed") or signs in through a browser (method "browser"), not ${JSON.stringify(method)}.`
        );
      const { status, problem } = await deps.takeUpLogin(provider);
      if (status.auth === 'ok') return { outcome: 'succeeded', output: { provider: status } };
      return failed(
        problem?.code ?? status.reason ?? 'provider_login_missing',
        problem?.message ?? `The ${provider} login given to this machine is not used.`
      );
    }
    case 'provider.check_login': {
      const { provider, sealed } = operation.params;
      if (!runs(provider, deps))
        return failed(
          'validation_error',
          `provider.check_login needs params.provider set to a provider this controller runs; got ${JSON.stringify(provider)}.`
        );
      if (!deps.checkLogin || sealed === undefined)
        return failed(
          'operation_unsupported',
          'This controller checks logins only once they are given to it.'
        );
      const checked = await deps.checkLogin(provider, sealed);
      if ('problem' in checked) return failed(checked.problem.code, checked.problem.message);
      // Fixed words only: nothing the provider said, and nothing of the key.
      if (checked.verdict === 'ok') return { outcome: 'succeeded', output: { verdict: 'ok' } };
      if (checked.verdict === 'rejected')
        return failed('login_rejected', `The provider didn't accept this ${provider} login.`);
      if (checked.verdict === 'unsubscribed' || checked.verdict === 'no_model')
        return failed('login_rejected', loginRejected(provider, checked.verdict));
      return failed(
        'login_not_checked',
        `Couldn't reach the provider to check this ${provider} login.`
      );
    }
    case 'provider.sign_out': {
      const provider = operation.params.provider;
      if (!runs(provider, deps))
        return failed(
          'validation_error',
          `provider.sign_out needs params.provider set to a provider this controller runs; got ${JSON.stringify(provider)}.`
        );
      if (!deps.signOut)
        return failed(
          'operation_unsupported',
          'This controller keeps no sign-in of its own to sign out of: Switch takes back a login it gave instead.'
        );
      const signedOut = await deps.signOut(provider);
      if ('problem' in signedOut) return failed(signedOut.problem.code, signedOut.problem.message);
      return { outcome: 'succeeded', output: { provider: signedOut.status } };
    }
    default:
      return failed(
        'operation_unsupported',
        `This controller does not run '${operation.kind}' operations.`
      );
  }
}

/**
 * Which account a Kiro browser sign-in is with (`params.kiro`, sent only by a
 * Switch this controller told it can: `provider.login.kiro_choice`), as the
 * server sends it. The start URL and region are checked again where the
 * sign-in starts (`kiroLoginArgs`).
 */
const kiroSignInParam = z.discriminatedUnion('via', [
  z.object({ via: z.literal('builder-id') }),
  z.object({ via: z.literal('google') }),
  z.object({ via: z.literal('github') }),
  z.object({
    via: z.literal('identity-center'),
    start_url: z.string().min(1).max(512),
    region: z.string().min(1).max(32),
  }),
]);

/** `params.kiro` as a Kiro sign-in choice, or why it can't be one. */
export function kiroSignInOf(value: unknown): { kiro?: KiroSignIn } | { problem: string } {
  if (value === undefined) return {};
  const parsed = kiroSignInParam.safeParse(value);
  if (!parsed.success)
    return {
      problem: `provider.login's params.kiro is not a Kiro sign-in choice: ${JSON.stringify(value)}.`,
    };
  const choice = parsed.data;
  return {
    kiro:
      choice.via === 'identity-center'
        ? { via: 'identity-center', startUrl: choice.start_url, region: choice.region }
        : { via: choice.via },
  };
}

/** A browser sign-in, which waits minutes on a person rather than on this machine. */
function isBrowserLogin(operation: Operation): boolean {
  return operation.kind === 'provider.login' && operation.params.method === 'browser';
}

async function runAndReport(operation: Operation, deps: OperationDeps): Promise<void> {
  let result: OperationResult;
  try {
    result = await executeOperation(operation, deps);
  } catch (error) {
    if (isRevoked(error)) throw error;
    deps.log.error('Operation failed', { operationId: operation.id, error: errorMessage(error) });
    result = failed('internal', errorMessage(error));
  }
  await deps.client.operationResult(operation.id, result);
  deps.log.info('Operation finished', {
    operationId: operation.id,
    kind: operation.kind,
    outcome: result.outcome,
    ...(result.outcome === 'failed' ? { code: result.error.code } : {}),
  });
}

/**
 * Lists the pending operations, then claims, runs and reports each in turn. An
 * operation another controller instance claimed first, or that was cancelled,
 * is skipped. A browser sign-in runs beside the others rather than before
 * them, as it waits on a person for minutes. Returns how many this call ran
 * or started.
 */
export async function processPendingOperations(deps: OperationDeps): Promise<number> {
  const pending = await deps.client.pendingOperations();
  let ran = 0;
  for (const listed of pending) {
    let operation: Operation;
    try {
      operation = await deps.client.claimOperation(listed.id);
    } catch (error) {
      if (
        error instanceof ControllerApiError &&
        ['already_claimed', 'cancelled', 'lease_expired', 'not_found'].includes(error.code)
      ) {
        deps.log.debug('Skipping an operation that is no longer this controller’s', {
          operationId: listed.id,
          code: error.code,
        });
        continue;
      }
      throw error;
    }
    ran++;
    if (isBrowserLogin(operation)) {
      void runAndReport(operation, deps).catch((error: unknown) =>
        deps.log.warn('A browser sign-in ended without its result reaching Switch', {
          operationId: operation.id,
          error: errorMessage(error),
        })
      );
      continue;
    }
    await runAndReport(operation, deps);
  }
  return ran;
}
