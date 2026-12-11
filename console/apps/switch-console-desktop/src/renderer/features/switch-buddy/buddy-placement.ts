import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';

/**
 * Whether the server offers this person a cloud box for switch-buddy.
 *
 * - `cloud`: the server offers this person a cloud box here, so the buddy
 *   can run on it or on this computer ({@link buddyWhere} picks).
 * - `local`: only this computer, on a server that offers no cloud boxes (a
 *   local or self-hosted one, or Switch Cloud saying this workspace has none).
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
 * Whether a cloud box is offered, from whether the server's flags offer cloud agents
 * (`hosted_agents`) and its answer for this person's cloud boxes: a list
 * where they can have one, null where they cannot, undefined until it answers
 * (`error` when it could not).
 *
 * `placedInCloud`: an earlier answer on this visit offered the cloud box.
 * It stays offered whatever later polls say, so a box being claimed or
 * started is not dropped for this computer on one answer that it cannot be
 * had, or on one that failed.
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

/** Where switch-buddy can run: on this computer, or on the person's cloud box. */
export type BuddyPlace = 'local' | 'cloud';

/**
 * Which place the location switch starts on: the one with an AI provider
 * ready to start with. Cloud boxes come with every provider installed, so
 * where nothing is ready here the box is the place to sign one in; and
 * where both have one ready, this computer, which is already signed in.
 * Null while it is not known whether anything is ready here.
 */
export function defaultBuddyPlace(readyHere: boolean | null): BuddyPlace | null {
  if (readyHere === null) return null;
  return readyHere ? 'local' : 'cloud';
}

/**
 * Where the buddy is set up on this page, and whether the person may switch.
 *
 * - `checking`: not known yet; nothing is offered meanwhile.
 * - `local` / `cloud`: set up there. `switchable` when the server offers a
 *   cloud box too, so the provider picker carries the location switch.
 * - `unknown`: the person is on the cloud box, but asking the server about
 *   it failed (`error`); said with a way to ask again, and the switch.
 *
 * `chosen` is the place the person picked on the switch, if they did;
 * until then the place is {@link defaultBuddyPlace}.
 */
export type BuddyWhere =
  | { kind: 'checking' }
  | { kind: BuddyPlace; switchable: boolean }
  | { kind: 'unknown'; error: unknown };

export function buddyWhere(input: {
  placement: BuddyPlacement;
  chosen: BuddyPlace | null;
  readyHere: boolean | null;
}): BuddyWhere {
  const { placement } = input;
  if (placement.kind === 'local') return { kind: 'local', switchable: false };
  if (placement.kind === 'checking') return { kind: 'checking' };
  const place = input.chosen ?? defaultBuddyPlace(input.readyHere);
  if (place === null) return { kind: 'checking' };
  if (place === 'local') return { kind: 'local', switchable: true };
  return placement.kind === 'unknown'
    ? { kind: 'unknown', error: placement.error }
    : { kind: 'cloud', switchable: true };
}
