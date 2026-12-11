import type { ProviderReadiness } from '@switch-console/agent-providers';
import type { CredentialChange, GatewayCli } from '../reconcile';
import type { GatewayRecord } from '../runtime';
import type { GivenLogin } from '../sealed-logins';
import { ChatgptRefreshRefused } from './chatgpt-tokens';
import { type GatewayPlan, gatewayPlanFor, type LoginCaches } from './gateway-logins';
import { keptGivenLogin } from './kept-logins';
import type { ProviderGateway } from './provider-gateway';

/** The provider gateway and what it needs, when the controller runs one. */
export type GatewayDeps = LoginCaches & {
  gateway: ProviderGateway;
  /** Logins already said to be refused, so each is said once (`agent:provider:revision`). */
  refusedSaid?: Set<string>;
};

/**
 * What an agent's credentials file holds for its given login when the
 * controller runs a provider gateway, and whether its running host must
 * restart for it:
 *
 * - a gateway-backed login is fronted by the gateway, and the file names only
 *   the agent's opaque token (`gateway`), never the login (`fileLogin` null);
 * - a new revision of the same kind of login is swapped inside the gateway:
 *   the host's environment doesn't change, so it doesn't restart;
 * - a token saved before a controller restart is registered again, so a host
 *   that outlived the controller keeps working;
 * - a login changed to another kind gets a new token, and the host restarts
 *   for its new environment (`'login'`, which waits for a turn);
 * - a login given where the agent had none gets a token too, and the host
 *   restarts at once (`'given'`): no turn of its can be using a login, and
 *   every one it starts until then would fail as not signed in;
 * - a gateway-backed login withdrawn stops working at once (`'withdrawn'`);
 * - a key given for a provider whose agents hold it on a box
 *   (`keptGivenLogin`: Copilot, Droid, Cline, Junie) is written to the file
 *   as on a machine of the person's own (`fileLogin`), and goes in its
 *   agents' environment;
 * - any other login the gateway can't front isn't handed to the agent at
 *   all (`refused`): a box offers only gateway-backed logins and kept keys,
 *   so no other plaintext login reaches the box.
 *
 * `change` is undefined when the gateway has nothing to say: the file's own
 * comparison then decides, as without a gateway.
 */
export function resolveGateway(
  agentId: string,
  owner: string | undefined,
  login: GivenLogin | null,
  saved: GatewayRecord | null,
  deps: GatewayDeps
): {
  fileLogin: GivenLogin | null;
  record: GatewayRecord | null;
  change?: CredentialChange;
  refused?: boolean;
} {
  const plan = login && !foreignLogin(owner, login) ? gatewayPlanFor(login, deps) : null;
  if (login && plan) {
    const kind = recordKind(login, plan);
    const same = saved !== null && saved.provider === login.provider && saved.kind === kind;
    if (same) {
      if (deps.gateway.has(agentId)) deps.gateway.update(agentId, plan.route);
      else deps.gateway.register(agentId, saved.token, plan.route);
      return { fileLogin: null, record: { ...saved, revision: login.revision }, change: false };
    }
    const token = deps.gateway.mint(agentId, plan.route);
    return {
      fileLogin: null,
      record: { token, provider: login.provider, kind, revision: login.revision },
      change: saved ? 'login' : 'given',
    };
  }
  if (login && !foreignLogin(owner, login) && keptGivenLogin(login)) {
    // The file's own comparison decides, unless a gateway token goes with it.
    if (!saved) return { fileLogin: login, record: null };
    deps.gateway.forget(agentId);
    return { fileLogin: login, record: null, change: 'login' };
  }
  if (saved) {
    deps.gateway.forget(agentId);
    if (!login) {
      deps.vertex.forget(saved.provider);
      deps.chatgpt.forget(owner, saved.provider);
    }
    // A login it can't front is refused, so the agent is left with none.
    return {
      fileLogin: null,
      record: null,
      change: 'withdrawn',
      ...(login ? { refused: true } : {}),
    };
  }
  return login
    ? { fileLogin: null, record: null, refused: true }
    : { fileLogin: null, record: null };
}

/**
 * Whether `login` is another person's than the agent's `owner`: such a login
 * is never fronted for the agent. Only told apart when the server names both,
 * as a server older than either names neither (and a stored assignment from
 * before them names no owner until it changes).
 */
export function foreignLogin(owner: string | undefined, login: GivenLogin): boolean {
  return owner !== undefined && login.owner !== undefined && owner !== login.owner;
}

/**
 * What an agent's gateway record names its login's kind by: the kind, with
 * the shape of the CLI's environment where it varies within the kind
 * (`GatewayPlan.shape`), so a revision that changes the environment (another
 * model provider, model or region) is a new login for the agent's host.
 */
export function recordKind(
  login: Pick<GivenLogin, 'kind'>,
  plan: Pick<GatewayPlan, 'shape'>
): string {
  return plan.shape === undefined ? login.kind : `${login.kind} ${plan.shape}`;
}

/**
 * The CLI's environment (and Codex's configuration) for an agent's
 * gateway-backed login, or null when it isn't one. `root` is the agent's own
 * state folder, for a CLI that keeps a file beside its login there.
 */
export function gatewayEnvironment(
  login: GivenLogin,
  record: GatewayRecord | null | undefined,
  deps: GatewayDeps,
  root?: string
): GatewayCli | null {
  if (!record || record.provider !== login.provider) return null;
  const plan = gatewayPlanFor(login, deps);
  if (!plan || record.kind !== recordKind(login, plan)) return null;
  const endpoint = deps.gateway.endpoint;
  return {
    env: plan.env(endpoint, record.token, root),
    codexConfig: plan.codexConfig ? plan.codexConfig(endpoint) : null,
  };
}

/**
 * A short-lived gateway token, and the CLI environment carrying it, for one
 * probe of a login (the test prompt): the probe's CLI calls the provider the
 * way a real agent does, through the gateway, and never holds the login. The
 * token works for two minutes and five calls at most; call `done` when the
 * probe ends, and it stops at once. Null when the gateway can't front the login.
 *
 * Codex is the exception: it reaches the gateway only through configuration,
 * which a probe can't carry, so its CLI would only say it isn't signed in.
 * The gateway answers for it instead (`readiness`), and for every ChatGPT
 * sign-in (OpenCode's too, whose CLI check reads only its own files): a
 * ChatGPT sign-in is signed in when the gateway holds a live access token for
 * it, renewing it if it must, exactly as an agent's first call would.
 */
export async function gatewayProbe(
  probeId: string,
  login: GivenLogin,
  deps: GatewayDeps
): Promise<
  { env: Record<string, string>; done: () => void } | { readiness: ProviderReadiness } | null
> {
  const plan = gatewayPlanFor(login, deps);
  if (!plan) return null;
  if (plan.codexConfig || plan.route.provider === 'chatgpt')
    return { readiness: await gatewayReadiness(plan.route.credential) };
  const token = deps.gateway.mintProbe(probeId, plan.route);
  let ended = false;
  return {
    env: plan.env(deps.gateway.endpoint, token),
    done: () => {
      if (ended) return;
      ended = true;
      deps.gateway.forgetProbe(probeId);
    },
  };
}

async function gatewayReadiness(credential: () => Promise<unknown>): Promise<ProviderReadiness> {
  try {
    await credential();
    return {
      status: 'authenticated',
      message: 'Signed in, through the provider gateway.',
      models: [],
    };
  } catch (error) {
    if (error instanceof ChatgptRefreshRefused)
      return { status: 'unauthenticated', message: error.message, models: [] };
    return {
      status: 'unknown',
      message:
        error instanceof Error ? error.message : 'The provider gateway could not check this login.',
      models: [],
    };
  }
}
