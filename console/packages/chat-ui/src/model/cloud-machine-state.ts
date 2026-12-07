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
 * What of a Switch Cloud machine says whether it rests: both apps' copies of
 * the server's machine carry these. `start.kind` is `first` until a box has
 * ever been ready.
 */
export type RestingFields = Pick<
  CloudMachine,
  | 'state'
  | 'desired_state'
  | 'sleeping'
  | 'stopped_by_admin'
  | 'error_code'
  | 'retain_until'
  | 'backend'
> & { start?: { kind: string } | null };

function isRetained(machine: RestingFields): boolean {
  return (
    machine.desired_state === 'retained' ||
    (machine.state === 'retained' && machine.desired_state !== 'running')
  );
}

function isBox(machine: RestingFields): boolean {
  return machine.backend === 'box';
}

function isBeingDeleted(machine: RestingFields, now: number): boolean {
  if (machine.state === 'error' && machine.error_code === 'machine_needs_attention') return false;
  return (
    machine.state === 'deleting' ||
    machine.desired_state === 'deleted' ||
    (isRetained(machine) &&
      machine.retain_until !== null &&
      Date.parse(machine.retain_until) <= now)
  );
}

export function isMachineAsleep(machine: RestingFields, now: number): boolean {
  return (
    machine.sleeping &&
    !isAdminStopped(machine) &&
    !isBeingDeleted(machine, now) &&
    machine.state !== 'error' &&
    !isRetained(machine)
  );
}

function isAdminStopped(machine: RestingFields): boolean {
  return machine.stopped_by_admin;
}

/**
 * Why a Switch Cloud machine is not connected when that is no trouble:
 * `asleep` after it went idle (the next message wakes it), `put-away` for a
 * box put away unused (Start brings it back), `retained` for a v1 machine
 * put away with no agents left (its files kept for now), `stopped` by its
 * owner, `starting` on a box's first start and `waking` on any other. Red is
 * for what is left: an error, an administrator's stop, deletion.
 */
export type MachineRest = 'asleep' | 'put-away' | 'retained' | 'stopped' | 'starting' | 'waking';

export function cloudMachineRest(machine: RestingFields, now: number): MachineRest | null {
  if (isAdminStopped(machine) || isBeingDeleted(machine, now) || machine.state === 'error')
    return null;
  if (isRetained(machine)) return isBox(machine) ? 'put-away' : 'retained';
  if (isMachineAsleep(machine, now)) return 'asleep';
  if (machine.desired_state === 'stopped') return 'stopped';
  if (machine.desired_state === 'running' && machine.state !== 'ready')
    return machine.start?.kind === 'first' ? 'starting' : 'waking';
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
  machines: readonly (RestingFields & { controller_id: string | null })[] | null | undefined,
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
