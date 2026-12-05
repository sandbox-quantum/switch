import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';

/**
 * Where Meet switch-buddy puts the buddy unless the person picks otherwise.
 *
 * - `cloud`: the server offers this person a Switch Cloud box here, so the
 *   buddy goes on it, as the web dashboard's Get started does.
 * - `local`: this computer, on a server that offers no cloud boxes (a local
 *   or self-hosted one, or Switch Cloud saying this workspace has none).
 * - `checking`: the server has not said yet; nothing can be picked meanwhile.
 * - `unknown`: asking the server failed (`error`); it is said, with a way to
 *   ask again, rather than guessed either way.
 */
export type BuddyPlacement =
  | { kind: 'checking' }
  | { kind: 'cloud' }
  | { kind: 'local' }
  | { kind: 'unknown'; error: unknown };

/**
 * Where the buddy goes, from whether the server's flags offer cloud agents
 * (`hosted_agents`) and its answer for this person's cloud boxes: a list
 * where they can have one, null where they cannot, undefined until it answers
 * (`error` when it could not).
 *
 * `placedInCloud`: an earlier answer on this visit put it on the cloud box.
 * It stays there whatever later polls say, so a box being claimed or started
 * is not dropped for this computer on one answer that it cannot be had, or
 * on one that failed.
 */
export function buddyPlacement(input: {
  cloudOffered: boolean;
  cloudMachines: CloudMachine[] | null | undefined;
  error: unknown;
  placedInCloud: boolean;
}): BuddyPlacement {
  if (!input.cloudOffered) return { kind: 'local' };
  if (input.placedInCloud) return { kind: 'cloud' };
  if (input.cloudMachines === null) return { kind: 'local' };
  if (Array.isArray(input.cloudMachines)) return { kind: 'cloud' };
  if (input.error) return { kind: 'unknown', error: input.error };
  return { kind: 'checking' };
}
