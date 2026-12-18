import {
  type CloudRest,
  cloudRest,
  type MachineAtRest,
} from '@switch-console/chat-ui/model/cloud-machine-state';

// Asleep or waking is told by one rule, shared with the dashboard.
export { type CloudRest, cloudRest };

/**
 * `cloudRest` for the machine an agent runs on, from the state of the agent's
 * device too: a device that is connected again is awake, whatever the
 * machine's own row says yet, so it never reads as waking up once it is back.
 */
export function agentCloudRest(
  deviceState: string | undefined,
  machine: MachineAtRest | undefined,
  now: number
): CloudRest {
  if (deviceState === 'online') return null;
  return cloudRest(machine, now);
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
