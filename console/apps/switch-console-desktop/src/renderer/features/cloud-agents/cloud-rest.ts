import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import { isBoxGettingReady, isMachineAsleep } from './cloud-machine-state';

/**
 * Switch Cloud at rest, as the sidebar tells it: `asleep` after its idle time,
 * `waking` once it was asked to start again and until it is ready, null
 * otherwise (awake, stopped by its owner, in error, or no machine). A first
 * start, and a box waiting for room in Switch Cloud, are not a wake: they
 * take minutes, not the half minute a wake does, and the machine's own card
 * says how they stand.
 */
export type CloudRest = 'asleep' | 'waking' | null;

export function cloudRest(machine: CloudMachine | undefined, now: number): CloudRest {
  if (machine === undefined) return null;
  if (isMachineAsleep(machine, now)) return 'asleep';
  // `start` is said only once the box is on its way up; before that, a box
  // asked to run again has no start to describe, and is a wake all the same.
  if (
    isBoxGettingReady(machine, now) &&
    machine.start?.kind !== 'first' &&
    !machine.start?.waiting_for_room
  )
    return 'waking';
  return null;
}

/** What the sidebar says about Switch Cloud at rest, and over its agents. */
export const CLOUD_REST_TEXT: Record<'asleep' | 'waking', { title: string; detail: string }> = {
  asleep: {
    title: 'Switch Cloud is asleep',
    detail: 'It slept after a while with nothing to do, and wakes as soon as you are back.',
  },
  waking: {
    title: 'Switch Cloud is waking up',
    detail: 'Your cloud agents come back in about half a minute.',
  },
};

/** At most one wake a minute per workspace: focus, clicks and keys come often. */
export const WAKE_EVERY_MS = 60_000;

/** After a wake that failed, how soon the next sign of the person tries again. */
export const WAKE_RETRY_MS = 15_000;

/** After the server said there is no machine to wake, how long before asking again. */
export const WAKE_NONE_MS = 10 * 60_000;

/** When the next wake for each workspace (`wakeKey`) is due. */
const nextWake = new Map<string, number>();

/**
 * What a wake is counted by: the server and the workspace of it on screen. A
 * person's box is one per workspace, so a wake sent for one workspace never
 * holds off the wake for another on the same server.
 */
export function wakeKey(serverId: string, workspaceId: string | null): string {
  return `${serverId}\n${workspaceId ?? ''}`;
}

/** Whether a wake for `key` is due at `now`, holding the next one off for a minute when it is. */
export function wakeDue(key: string, now: number, next: Map<string, number> = nextWake) {
  const due = next.get(key);
  if (due !== undefined && now < due) return false;
  next.set(key, now + WAKE_EVERY_MS);
  return true;
}

/**
 * How the wake sent at `now` ended, which sets when the next is due: sooner
 * after a failure, so a sleeping machine is not left asleep for a minute by
 * one lost request, and later where there is no machine to wake.
 */
export function wakeEnded(
  key: string,
  now: number,
  outcome: 'failed' | 'none',
  next: Map<string, number> = nextWake
) {
  next.set(key, now + (outcome === 'failed' ? WAKE_RETRY_MS : WAKE_NONE_MS));
}
