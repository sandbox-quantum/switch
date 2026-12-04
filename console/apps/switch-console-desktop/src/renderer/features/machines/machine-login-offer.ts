import {
  browserSignInOffer,
  type LoginKindOption,
  providerLoginKinds,
} from '@switch-console/chat-ui/model/provider-catalogue';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';

/**
 * Whether the machine signs a provider in through a browser on itself: a
 * Switch Cloud machine whose controller says it can. One that has not
 * reported yet runs Switch's own current image, so it is taken to; the server
 * says so if it is still starting.
 */
export function signsInWithBrowser(machine: OwnedMachine): boolean {
  return machine.cloud && (machine.browserSignIn || machine.lastSeenAt === null);
}

/**
 * The logins Console can give the machine for `provider`: on Switch Cloud the
 * browser sign-in on the machine first, as it is the only way to sign Cursor
 * and Antigravity in there. `note` says why a browser sign-in is missing
 * where an update would add it.
 */
export function machineLoginOffer(
  machine: OwnedMachine,
  provider: string
): { kinds: LoginKindOption[]; note: string | null } {
  const pasted = providerLoginKinds(provider, true, machine.cloud);
  if (!machine.cloud) return { kinds: pasted, note: null };
  const { kind, note } = browserSignInOffer(provider, true, signsInWithBrowser(machine));
  return { kinds: kind ? [kind, ...pasted] : pasted, note };
}

/** Whether Console has a Sign in for `provider` on the machine: a login to give, or why it can't. */
export function machineLoginShown(machine: OwnedMachine, provider: string): boolean {
  const offer = machineLoginOffer(machine, provider);
  return offer.kinds.length > 0 || offer.note !== null;
}
