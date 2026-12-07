import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';

/** Below this share of the disk free, the machine card warns that space is low. */
export const LOW_DISK_FRACTION = 0.1;

export type MachineAction = 'stop' | 'start' | 'retry';

export type MachineDisk = {
  usedPercent: number;
  availableBytes: number;
  totalBytes: number;
  low: boolean;
};

export type MachinePresentation = {
  label: string;
  /** A Switch Cloud box starting or coming back: the card says it's getting ready, never an error. */
  gettingReady: boolean;
  problem: string | null;
  retainUntil: string | null;
  disk: MachineDisk | null;
  actions: MachineAction[];
};

function isRetained(machine: CloudMachine): boolean {
  return (
    machine.desired_state === 'retained' ||
    (machine.state === 'retained' && machine.desired_state !== 'running')
  );
}

function isBeingDeleted(machine: CloudMachine, now: number): boolean {
  if (machine.state === 'error' && machine.error_code === 'machine_needs_attention') return false;
  return (
    machine.state === 'deleting' ||
    machine.desired_state === 'deleted' ||
    (isRetained(machine) &&
      machine.retain_until !== null &&
      Date.parse(machine.retain_until) <= now)
  );
}

/**
 * Asleep, as the machine card would say: a sleeping machine that is also being
 * deleted, in error or retained is shown as that instead.
 */
export function isMachineAsleep(machine: CloudMachine, now: number): boolean {
  return (
    machine.sleeping &&
    !isAdminStopped(machine) &&
    !isBeingDeleted(machine, now) &&
    machine.state !== 'error' &&
    !isRetained(machine)
  );
}

function isBox(machine: CloudMachine): boolean {
  return machine.backend === 'box';
}

/** The words for a box starting or coming back (designer, 10a copy v1). */
export const GETTING_READY_LABEL = 'Getting your cloud box ready';

/** A box asked to run that isn't up yet: starting, or brought back after it was put away. */
export function isBoxGettingReady(machine: CloudMachine, now: number): boolean {
  return (
    isBox(machine) &&
    machine.desired_state === 'running' &&
    machine.state !== 'ready' &&
    machine.state !== 'error' &&
    !isAdminStopped(machine) &&
    !isBeingDeleted(machine, now)
  );
}

/**
 * Past this since a box's start began, the card says it is taking longer than
 * usual and offers Try again, which starts it over: Core's `STALLED_START`,
 * before which it refuses that retry.
 */
export const GETTING_READY_SLOW_MS = 2 * 60 * 1000;

/**
 * The same point for a first start on a box made from scratch rather than
 * taken from the warm pool (`start.from_pool` false), which routinely takes
 * several minutes: calling it slow at two would offer a Try again the server
 * refuses while the box is still being made.
 */
export const FRESH_BOX_SLOW_MS = 8 * 60 * 1000;

/**
 * When this Console first saw each box start (by machine and revision), for a
 * server that keeps no clock for it. One per run, so leaving the card and
 * coming back does not start the wait again.
 */
export class FirstSeenStarts {
  private readonly seen = new Map<string, number>();

  began(machine: CloudMachine, now: number): number {
    const key = `${machine.machine_id}@${machine.revision}`;
    const seen = this.seen.get(key);
    if (seen !== undefined) return seen;
    this.seen.set(key, now);
    return now;
  }
}

export const firstSeenStarts = new FirstSeenStarts();

/**
 * What the card says under a box getting ready: still within the usual time,
 * waiting for room in Switch Cloud (nothing to retry), or slow. A slow start
 * can be started over (`retry`) only where the server says the box is starting
 * (`start`), which is where it takes that retry; elsewhere the card just says so.
 */
export type GettingReadyNotice =
  | { kind: 'starting' }
  | { kind: 'waiting_for_room' }
  | { kind: 'slow'; retry: boolean };

/** The notice for a box getting ready, or null when it is not getting ready. */
export function gettingReadyNotice(
  machine: CloudMachine,
  now: number,
  firstSeen: FirstSeenStarts
): GettingReadyNotice | null {
  if (!isBoxGettingReady(machine, now)) return null;
  if (machine.start?.waiting_for_room) return { kind: 'waiting_for_room' };
  const since = machine.start?.since ? Date.parse(machine.start.since) : Number.NaN;
  const began = Number.isNaN(since) ? firstSeen.began(machine, now) : since;
  const slowAfter =
    machine.start?.kind === 'first' && machine.start.from_pool === false
      ? FRESH_BOX_SLOW_MS
      : GETTING_READY_SLOW_MS;
  if (now - began < slowAfter) return { kind: 'starting' };
  return { kind: 'slow', retry: Boolean(machine.start) };
}

/** A server administrator holds the machine stopped; only they can release it. */
function isAdminStopped(machine: CloudMachine): boolean {
  return machine.stopped_by_admin;
}

function machineLabel(machine: CloudMachine, now: number): string {
  if (isAdminStopped(machine)) return 'Stopped by an administrator';
  if (isBeingDeleted(machine, now)) return 'Deleting disk…';
  if (machine.state === 'error') return 'Error';
  // A box put away while its person was away reads as asleep: Start brings it
  // back. Never "retained" on a box (designer, 10a).
  if (isRetained(machine)) return isBox(machine) ? 'Sleeping' : 'Retained';
  if (isBoxGettingReady(machine, now)) return GETTING_READY_LABEL;
  if (isMachineAsleep(machine, now)) return 'Sleeping';
  if (machine.desired_state === 'stopped')
    return machine.state === 'stopped' ? 'Stopped' : 'Stopping…';
  if (machine.state === 'ready') return 'Ready';
  return 'Provisioning';
}

/**
 * Why a Switch Cloud machine is not connected when that is no trouble:
 * `asleep` after it went idle (the next message wakes it), `put-away` for a
 * box put away while its person was away (Start brings it back), `stopped` by
 * its owner, or `waking` while it starts. Null when none of these is why: it
 * is in error, stopped by an administrator, being deleted, or should be up.
 */
export type CloudMachineRest = 'asleep' | 'put-away' | 'stopped' | 'waking' | null;

export function cloudMachineRest(machine: CloudMachine, now: number): CloudMachineRest {
  if (isAdminStopped(machine) || isBeingDeleted(machine, now) || machine.state === 'error')
    return null;
  if (isRetained(machine)) return isBox(machine) ? 'put-away' : null;
  if (isMachineAsleep(machine, now)) return 'asleep';
  if (machine.desired_state === 'stopped') return 'stopped';
  if (machine.desired_state === 'running' && machine.state !== 'ready') return 'waking';
  return null;
}

function machineProblem(machine: CloudMachine, now: number): string | null {
  if (isAdminStopped(machine))
    return 'A server administrator stopped the machine. Contact them to have it released.';
  if (isBeingDeleted(machine, now)) return null;
  if (machine.error_code === 'disk_full') return 'The machine’s disk is full.';
  if (machine.state !== 'error') return null;
  if (machine.error_code === 'machine_needs_attention')
    return 'The machine needs attention. Contact your server administrator.';
  if (machine.error_code === 'machine_connect_timeout')
    return 'The machine did not connect in time. Retry, and if it fails again contact your server administrator.';
  return machine.error ?? 'The machine could not start.';
}

function machineDisk(machine: CloudMachine): MachineDisk | null {
  if (!machine.disk || machine.disk.total_bytes === 0) return null;
  const { total_bytes: totalBytes, available_bytes: availableBytes } = machine.disk;
  return {
    usedPercent: Math.round(((totalBytes - availableBytes) / totalBytes) * 100),
    availableBytes,
    totalBytes,
    low: availableBytes < totalBytes * LOW_DISK_FRACTION,
  };
}

function machineActions(machine: CloudMachine, now: number): MachineAction[] {
  if (isAdminStopped(machine)) return [];
  if (isBeingDeleted(machine, now)) return [];
  if (machine.state === 'error')
    return machine.error_code === 'machine_needs_attention' ? [] : ['retry'];
  // A box that was put away comes back with Start (Core claims it as it would
  // from the new-agent form).
  if (isBox(machine) && isRetained(machine)) return ['start'];
  if (
    isRetained(machine) ||
    machine.state === 'retained' ||
    machine.state === 'deleting' ||
    machine.state === 'deleted' ||
    machine.desired_state === 'deleted'
  )
    return [];
  const actions: MachineAction[] = [];
  if (machine.desired_state === 'running' || machine.sleeping) actions.push('stop');
  if (machine.desired_state === 'stopped') actions.push('start');
  return actions;
}

/** What the machine card shows for a machine: its state, trouble, disk and actions. */
export function machinePresentation(machine: CloudMachine, now: number): MachinePresentation {
  return {
    label: machineLabel(machine, now),
    gettingReady: isBoxGettingReady(machine, now),
    problem: machineProblem(machine, now),
    retainUntil:
      !isBox(machine) &&
      isRetained(machine) &&
      !isAdminStopped(machine) &&
      !isBeingDeleted(machine, now) &&
      machine.state !== 'error' &&
      machine.retain_until !== null &&
      Date.parse(machine.retain_until) > now
        ? machine.retain_until
        : null,
    disk: machineDisk(machine),
    actions: machineActions(machine, now),
  };
}
