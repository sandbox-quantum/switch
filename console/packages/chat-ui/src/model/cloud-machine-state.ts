import type { CloudMachine } from '../contracts/switch-servers';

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
  problem: string | null;
  retainUntil: string | null;
  disk: MachineDisk | null;
  actions: MachineAction[];
};

/**
 * What telling a machine asleep or waking needs of it. Looser than
 * `CloudMachine` (plain strings), so Switch Console's own machine type, read
 * from the wire, is taken as it is.
 */
export type MachineAtRest = Pick<
  CloudMachine,
  'sleeping' | 'stopped_by_admin' | 'error_code' | 'retain_until'
> & {
  state: string;
  desired_state: string;
  backend?: string;
  start?: { kind: string; waiting_for_room: boolean } | null;
};

function isRetained(machine: MachineAtRest): boolean {
  return (
    machine.desired_state === 'retained' ||
    (machine.state === 'retained' && machine.desired_state !== 'running')
  );
}

function isBeingDeleted(machine: MachineAtRest, now: number): boolean {
  if (machine.state === 'error' && machine.error_code === 'machine_needs_attention') return false;
  return (
    machine.state === 'deleting' ||
    machine.desired_state === 'deleted' ||
    (isRetained(machine) &&
      machine.retain_until !== null &&
      Date.parse(machine.retain_until) <= now)
  );
}

export function isMachineAsleep(machine: MachineAtRest, now: number): boolean {
  return (
    machine.sleeping &&
    !isAdminStopped(machine) &&
    !isBeingDeleted(machine, now) &&
    machine.state !== 'error' &&
    !isRetained(machine)
  );
}

function isAdminStopped(machine: MachineAtRest): boolean {
  return machine.stopped_by_admin;
}

/**
 * Switch Cloud at rest, the one rule Switch Console's sidebar and the
 * dashboard both tell it by: `asleep` after its idle time, `waking` once a
 * box was asked to run again and until it is ready, null otherwise (awake,
 * stopped by its owner or an administrator, in error, put away, being
 * deleted, or no machine).
 *
 * A first start, a box waiting for room, and a v1 machine's boot are not a
 * wake: they take minutes, not the half minute a wake does. `start` is said
 * only once the box is on its way up, so a box asked to run with none said
 * is a wake all the same.
 */
export type CloudRest = 'asleep' | 'waking' | null;

export function cloudRest(machine: MachineAtRest | undefined, now: number): CloudRest {
  if (machine === undefined) return null;
  if (isMachineAsleep(machine, now)) return 'asleep';
  if (
    machine.backend === 'box' &&
    machine.desired_state === 'running' &&
    machine.state !== 'ready' &&
    machine.state !== 'error' &&
    !isAdminStopped(machine) &&
    !isBeingDeleted(machine, now) &&
    machine.start?.kind !== 'first' &&
    !machine.start?.waiting_for_room
  )
    return 'waking';
  return null;
}

function machineLabel(machine: CloudMachine, now: number): string {
  if (isAdminStopped(machine)) return 'Stopped by an administrator';
  if (isBeingDeleted(machine, now)) return 'Deleting disk…';
  if (machine.state === 'error') return 'Error';
  if (isRetained(machine)) return 'Retained';
  if (isMachineAsleep(machine, now)) return 'Sleeping';
  if (machine.desired_state === 'stopped')
    return machine.state === 'stopped' ? 'Stopped' : 'Stopping…';
  if (machine.state === 'ready') return 'Ready';
  return 'Provisioning';
}

function machineProblem(machine: CloudMachine, now: number): string | null {
  if (isAdminStopped(machine))
    return 'An administrator stopped the device. Contact them to have it released.';
  if (isBeingDeleted(machine, now)) return null;
  if (machine.error_code === 'disk_full') return "The device's disk is full.";
  if (machine.state !== 'error') return null;
  if (machine.error_code === 'machine_needs_attention')
    return 'The device needs attention. Contact your administrator.';
  if (machine.error_code === 'machine_connect_timeout')
    return 'The device did not connect in time. Retry, and if it fails again contact your administrator.';
  return machine.error ?? 'The device could not start.';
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

export function machinePresentation(machine: CloudMachine, now: number): MachinePresentation {
  return {
    label: machineLabel(machine, now),
    problem: machineProblem(machine, now),
    retainUntil:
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

/**
 * What signing a provider in on a machine, or checking one, takes as the
 * machine stands now:
 * - `online`: it is up, so the request runs at once.
 * - `waking`: Switch Cloud asleep, waking or starting. The request wakes a
 *   sleeping one and waits for it, so it goes ahead; the person is told it
 *   takes a moment.
 * - `start`: Switch Cloud its owner stopped, or put away. Only its owner
 *   starts it, so they are asked first.
 * - `blocked`: Switch Cloud nobody here can start (`reason` says why).
 * - `offline`: a computer that is not connected, which nothing here can wake.
 */
export type ProviderAccess =
  | { kind: 'online' }
  | { kind: 'waking' }
  | { kind: 'start' }
  | { kind: 'blocked'; reason: string }
  | { kind: 'offline' };

export function providerAccess(
  online: boolean,
  cloud: MachineAtRest | undefined,
  now: number
): ProviderAccess {
  // A machine still connected while it stops counts as stopped: a request
  // sent to it now would wait until it runs again.
  const stopping =
    cloud !== undefined && cloud.desired_state !== 'running' && !isMachineAsleep(cloud, now);
  if (online && !stopping) return { kind: 'online' };
  if (cloud === undefined) return { kind: 'offline' };
  if (isAdminStopped(cloud))
    return {
      kind: 'blocked',
      reason: 'an administrator stopped it. Contact them to have it released.',
    };
  if (isBeingDeleted(cloud, now)) return { kind: 'offline' };
  if (cloud.state === 'error')
    return { kind: 'blocked', reason: 'it is in error. Retry it from its machine card first.' };
  if (isMachineAsleep(cloud, now) || cloud.desired_state === 'running') return { kind: 'waking' };
  // Start brings a box that was put away back too (the server claims it again).
  if (cloud.desired_state === 'stopped' || (isRetained(cloud) && cloud.backend === 'box'))
    return { kind: 'start' };
  return { kind: 'offline' };
}
