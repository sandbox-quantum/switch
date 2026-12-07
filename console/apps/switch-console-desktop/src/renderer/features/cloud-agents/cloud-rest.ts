import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import { isBoxGettingReady, isMachineAsleep } from './cloud-machine-state';

/**
 * Switch Cloud at rest, as the sidebar tells it: `asleep` after its idle time,
 * `waking` once it was asked to start and until it is ready, null otherwise
 * (awake, stopped by its owner, in error, or no machine).
 */
export type CloudRest = 'asleep' | 'waking' | null;

export function cloudRest(machine: CloudMachine | undefined, now: number): CloudRest {
  if (machine === undefined) return null;
  if (isMachineAsleep(machine, now)) return 'asleep';
  if (isBoxGettingReady(machine, now)) return 'waking';
  return null;
}

/** What the sidebar says about Switch Cloud at rest, and over its agents. */
export const CLOUD_REST_TEXT: Record<'asleep' | 'waking', { title: string; detail: string }> = {
  asleep: {
    title: 'Switch Cloud is asleep',
    detail: 'It slept after a while with nothing to do. It wakes now that you are back.',
  },
  waking: {
    title: 'Switch Cloud is waking up',
    detail: 'Your cloud agents come back in about half a minute.',
  },
};

/** At most one wake a minute per server: focus comes and goes often. */
export const WAKE_EVERY_MS = 60_000;

const lastWake = new Map<string, number>();

/** Whether a wake for `serverId` is due at `now`, recording it when it is. */
export function wakeDue(serverId: string, now: number, last: Map<string, number> = lastWake) {
  const previous = last.get(serverId);
  if (previous !== undefined && now - previous < WAKE_EVERY_MS) return false;
  last.set(serverId, now);
  return true;
}
