import { LOGIN_NOT_CONFIRMED, type OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import type { AgentProviderDefinition } from '@shared/core/providers/agent-provider-registry';

/**
 * Where a provider stands on this computer, as its agent controller last
 * reported it to Switch: what Switch checks before it will create an agent
 * with it, so the one answer the buddy pages go by.
 *
 * `checking`: no report on it yet — the controller is still starting, or has
 * not checked it. `unconfirmed`: signed in, perhaps, with a login kept where
 * the check can't read it (an OS keychain); Check again tries it.
 */
export type BuddyProviderState = 'ready' | 'sign-in' | 'unconfirmed' | 'install' | 'checking';

export type BuddyProvider = {
  id: string;
  name: string;
  state: BuddyProviderState;
  /** What the machine said about its login, when it is not ready; null when nothing. */
  detail: string | null;
  /** False when signing in would not make it ready: `detail` says what would. */
  loginHelps: boolean;
};

export function buddyProviders(
  providers: readonly Pick<AgentProviderDefinition, 'id' | 'name'>[],
  machine: Pick<OwnedMachine, 'providers'> | null
): BuddyProvider[] {
  return providers.map((provider) => {
    const reported = machine?.providers.find((entry) => entry.provider === provider.id);
    const state: BuddyProviderState = !reported
      ? 'checking'
      : reported.ready
        ? 'ready'
        : reported.problem === 'not installed'
          ? 'install'
          : reported.problem === 'login not checked yet'
            ? 'checking'
            : reported.problem === LOGIN_NOT_CONFIRMED
              ? 'unconfirmed'
              : 'sign-in';
    return {
      id: provider.id,
      name: provider.name,
      state,
      detail: reported?.detail ?? null,
      loginHelps: reported?.loginHelps ?? true,
    };
  });
}

/** How many providers Meet switch-buddy offers to start with outright; the rest are a click further. */
export const START_BUTTONS = 2;

/** The order the "Start with …" buttons go in: the most used first. */
const PREFERRED = ['claude', 'codex'];

function startOrder(providers: BuddyProvider[]): BuddyProvider[] {
  const rank = (id: string) => {
    const at = PREFERRED.indexOf(id);
    return at === -1 ? PREFERRED.length : at;
  };
  return [...providers].sort((a, b) => rank(a.id) - rank(b.id));
}

/**
 * The "Start with …" buttons, once they can be decided, or null while not.
 *
 * Decided as soon as the preferred providers (Claude Code, Codex) are known
 * and one of them is ready: their checks are quick, while the others start a
 * process of their own to answer and are rarely the ones offered. With
 * neither ready, every check is waited for, or until `outOfPatience`.
 */
export function startButtons(
  providers: BuddyProvider[],
  outOfPatience: boolean
): BuddyProvider[] | null {
  const known = (provider: BuddyProvider) => provider.state !== 'checking';
  const preferred = providers.filter((provider) => PREFERRED.includes(provider.id));
  const decided =
    outOfPatience ||
    providers.every(known) ||
    (preferred.every(known) && preferred.some((provider) => provider.state === 'ready'));
  if (!decided) return null;
  return startOrder(providers.filter((provider) => provider.state === 'ready')).slice(
    0,
    START_BUTTONS
  );
}

/**
 * Whether a provider is ready on this computer, for which place the location
 * switch starts on: yes as soon as one is; no once the preferred ones
 * (Claude Code, Codex) are known and neither is, or every check is back, or
 * `outOfPatience`. The others' checks are slow and rarely change the answer,
 * so the page does not wait on them to offer the cloud box. Null meanwhile.
 */
export function readyHere(providers: BuddyProvider[], outOfPatience: boolean): boolean | null {
  if (providers.some((provider) => provider.state === 'ready')) return true;
  const known = (provider: BuddyProvider) => provider.state !== 'checking';
  const preferred = providers.filter((provider) => PREFERRED.includes(provider.id));
  if (outOfPatience || providers.every(known) || (preferred.length > 0 && preferred.every(known)))
    return false;
  return null;
}
