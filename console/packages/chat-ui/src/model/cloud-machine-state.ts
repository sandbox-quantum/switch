import type { CloudMachine } from '../contracts/switch-servers';
import type { Tone } from '../primitives/tone-pill';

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
  start?: { kind: string; waiting_for_room?: boolean } | null;
};

function isRetained(machine: MachineAtRest): boolean {
  return (
    machine.desired_state === 'retained' ||
    (machine.state === 'retained' && machine.desired_state !== 'running')
  );
}

function isBox(machine: MachineAtRest): boolean {
  return machine.backend === 'box';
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

/**
 * Why a Switch Cloud machine is not connected when that is no trouble:
 * `asleep` after it went idle (the next message wakes it), `put-away` for a
 * box put away unused (Start brings it back), `retained` for a v1 machine
 * put away with no agents left (its files kept for now), `stopped` by its
 * owner, `waking` for a wake as `cloudRest` tells one, and `starting` for a
 * first start, a box waiting for room or a v1 machine's boot. Red is
 * for what is left: an error, an administrator's stop, deletion.
 */
export type MachineRest = 'asleep' | 'put-away' | 'retained' | 'stopped' | 'starting' | 'waking';

export function cloudMachineRest(machine: MachineAtRest, now: number): MachineRest | null {
  if (isAdminStopped(machine) || isBeingDeleted(machine, now) || machine.state === 'error')
    return null;
  if (isRetained(machine)) return isBox(machine) ? 'put-away' : 'retained';
  if (isMachineAsleep(machine, now)) return 'asleep';
  if (machine.desired_state === 'stopped') return 'stopped';
  if (machine.desired_state === 'running' && machine.state !== 'ready')
    return cloudRest(machine, now) === 'waking' ? 'waking' : 'starting';
  return null;
}

/**
 * Why a device is resting, from its owner's cloud machines as the server
 * lists them (null or undefined before they are read): only a Switch Cloud
 * device can be, and only while it is not connected. A device no cloud
 * machine enrolled as is not resting, so it reads as offline.
 */
export function deviceRest(
  device: { id: string; state: string },
  machines: readonly (MachineAtRest & { controller_id: string | null })[] | null | undefined,
  now: number
): MachineRest | null {
  if (device.state === 'online' || device.state === 'revoked' || !machines) return null;
  const machine = machines.find((candidate) => candidate.controller_id === device.id);
  return machine ? cloudMachineRest(machine, now) : null;
}

/** How a resting device is shown, the same in Switch Console and the web dashboard. */
export const MACHINE_REST_BADGE: Record<MachineRest, { label: string; tone: Tone; title: string }> =
  {
    asleep: { label: 'Asleep', tone: 'idle', title: 'Wakes on the next message.' },
    'put-away': {
      label: 'Asleep',
      tone: 'idle',
      title: 'Put away while it was unused. Start it to wake it.',
    },
    retained: {
      label: 'Asleep',
      tone: 'idle',
      title: 'Put away while it had no agents. Its files are kept for now.',
    },
    stopped: { label: 'Stopped', tone: 'idle', title: 'Stopped. Start it to run its agents.' },
    starting: { label: 'Starting', tone: 'warning', title: 'Switch is getting it ready.' },
    waking: { label: 'Waking up', tone: 'warning', title: 'Its agents run once it is up.' },
  };

/**
 * How an agent on a resting device is shown: its state, and a few words on
 * what brings it back.
 */
export function agentRestState(
  rest: MachineRest,
  machineWord: 'machine' | 'device'
): { label: string; tone: Tone; detail: string | null } {
  switch (rest) {
    case 'asleep':
      return { label: 'Asleep', tone: 'idle', detail: 'wakes on the next message' };
    case 'put-away':
      return { label: 'Asleep', tone: 'idle', detail: `start its ${machineWord} to wake it` };
    case 'retained':
      return { label: 'Asleep', tone: 'idle', detail: 'put away with no agents' };
    case 'stopped':
      return {
        label: machineWord === 'machine' ? 'Machine stopped' : 'Device stopped',
        tone: 'idle',
        detail: `start its ${machineWord} to run it`,
      };
    case 'starting':
      return { label: 'Starting', tone: 'warning', detail: null };
    case 'waking':
      return { label: 'Waking up', tone: 'warning', detail: null };
  }
}

/** A resting device said in a sentence about it, by name. */
export function machineRestSentence(name: string, rest: MachineRest): string {
  switch (rest) {
    case 'asleep':
      return `${name} is asleep. It wakes on the next message.`;
    case 'put-away':
      return `${name} is asleep. Start it from its page to wake it.`;
    case 'retained':
      return `${name} is asleep: it was put away with no agents.`;
    case 'stopped':
      return `${name} is stopped. Start it from its page to run the agent.`;
    case 'starting':
      return `${name} is starting.`;
    case 'waking':
      return `${name} is waking up.`;
  }
}

function machineLabel(machine: CloudMachine, now: number): string {
  if (isAdminStopped(machine)) return 'Stopped by an administrator';
  if (isBeingDeleted(machine, now)) return 'Deleting disk…';
  if (machine.state === 'error') return 'Error';
  if (isRetained(machine)) return isBox(machine) ? 'Sleeping' : 'Retained';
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

export function machinePresentation(machine: CloudMachine, now: number): MachinePresentation {
  return {
    label: machineLabel(machine, now),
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
