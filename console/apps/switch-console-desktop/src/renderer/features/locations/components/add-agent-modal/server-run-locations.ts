import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';

const MACHINE_PREFIX = 'machine:';

/** A run location naming one of the server's machines. */
export type MachineRunLocation = `machine:${string}`;

/** The run location value for one of the server's machines. */
export function machineRunLocation(machineId: string): MachineRunLocation {
  return `${MACHINE_PREFIX}${machineId}`;
}

/** The machine id a run location value names, or null when it names no server machine. */
export function machineIdOf(runLocation: string): string | null {
  return runLocation.startsWith(MACHINE_PREFIX) ? runLocation.slice(MACHINE_PREFIX.length) : null;
}

/** One entry in the Run location list. */
export type RunLocationOption = {
  value: string;
  label: string;
  /** The right-hand tag: what sort of machine it is. */
  tag: string;
  icon: 'monitor' | 'server' | 'cloud';
  disabled: boolean;
};

/**
 * The server's machines as Run location entries. Offline machines are listed,
 * but cannot be picked; but the owner's Switch Cloud machine, which the Switch
 * Cloud entry starts, is listed only while it is online.
 */
export function machineRunLocations(machines: OwnedMachine[]): RunLocationOption[] {
  return (
    machines
      .filter((machine) => !machine.cloud || machine.state === 'online')
      // A failed set-up's device, still being cleaned up: nothing runs there.
      .filter((machine) => !(machine.local?.kind === 'ssh-host' && machine.local.cleanup))
      .sort(
        (a, b) =>
          Number(b.local?.kind === 'this-computer') - Number(a.local?.kind === 'this-computer')
      )
      .map((machine) => {
        const offline = machine.state !== 'online';
        const name = machineLabel(machine);
        return {
          value: machineRunLocation(machine.id),
          label: offline ? `${name} (offline)` : name,
          tag:
            machine.local?.kind === 'this-computer'
              ? 'this Console'
              : machine.local?.kind === 'ssh-host'
                ? 'ssh'
                : machine.cloud
                  ? 'cloud'
                  : machine.kind,
          icon:
            machine.local?.kind === 'this-computer'
              ? 'monitor'
              : machine.cloud
                ? 'cloud'
                : 'server',
          disabled: offline,
        };
      })
  );
}

/**
 * What a machine is called here: "This computer" for the one this Console runs
 * on, rather than its host name; otherwise the name it has on the server.
 */
export function machineLabel(machine: OwnedMachine): string {
  return machine.local?.kind === 'this-computer' ? 'This computer' : machine.name;
}

/** Whether this computer is one of the server's machines. */
export function thisComputerIsMachine(machines: OwnedMachine[]): boolean {
  return machines.some((machine) => machine.local?.kind === 'this-computer');
}

/** Whether an SSH host is one of the server's machines. */
export function sshHostIsMachine(machines: OwnedMachine[], sshHost: string): boolean {
  return machines.some(
    (machine) =>
      machine.local?.kind === 'ssh-host' &&
      machine.local.sshHost === sshHost &&
      !machine.local.cleanup
  );
}

/**
 * The server machine a run location turned into: this computer (`local`) or an
 * SSH host once it is a machine on the server. Null when it is not one.
 */
export function machineFor(runLocation: string, machines: OwnedMachine[]): OwnedMachine | null {
  const id = machineIdOf(runLocation);
  if (id !== null) return machines.find((machine) => machine.id === id) ?? null;
  return (
    machines.find((machine) =>
      runLocation === 'local'
        ? machine.local?.kind === 'this-computer'
        : machine.local?.kind === 'ssh-host' &&
          machine.local.sshHost === runLocation &&
          !machine.local.cleanup
    ) ?? null
  );
}
