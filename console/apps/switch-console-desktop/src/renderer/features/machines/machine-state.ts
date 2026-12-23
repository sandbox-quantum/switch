import type { DeviceWords } from '@switch-console/chat-ui/contracts/devices';
import type { MachineRest } from '@switch-console/chat-ui/model/cloud-machine-state';
import { deviceState, type MachineCategory } from '@switch-console/chat-ui/model/device-state';
import { type MoveTarget, moveTargetOn } from '@switch-console/chat-ui/model/provider-placement';
import { agoLabel } from '@switch-console/chat-ui/model/server-times';
import {
  isCloudMachine,
  type MachineDetail,
  type OwnedMachine,
} from '@shared/core/managed-agents/managed-agents';
import { providerDisplayName } from '@shared/core/providers/agent-provider-registry';
import { isLoopbackUrl } from '@shared/core/switch-servers/loopback';
import { runsOnThisComputer, type SwitchServer } from '@shared/core/switch-servers/switch-servers';

/** How Switch Console words a device's state: a machine, on the Switch server it is connected to. */
export const CONSOLE_DEVICE_WORDS: DeviceWords = {
  machineWord: 'machine',
  switchLost: 'the Switch server it was connected to',
  loginsRow: 'Console sign-ins',
  providerName: (provider) => providerDisplayName(provider) ?? provider,
};

export const { machineConnection, machineKindLabel, controllerRelease, machineNotices } =
  deviceState(CONSOLE_DEVICE_WORDS);

export type { MoveTarget };

/**
 * Whether an agent running `provider` can be moved to `machine`
 * (`moveTargetOn`), by what the machine last reported to the server. `rest`
 * is why a Switch Cloud machine that is not connected rests
 * (`agentMachineRest`), and `offered` the providers the server runs.
 */
export function moveTarget(
  machine: OwnedMachine,
  provider: string,
  rest: MachineRest | null,
  offered: readonly { id: string; name: string }[]
): MoveTarget {
  return moveTargetOn({
    state: machine.state,
    rest,
    report: (id) => machine.providers.find((p) => p.provider === id),
    provider: { id: provider, name: providerDisplayName(provider) ?? provider },
    offered,
  });
}

/**
 * What an empty filter says: how a device of that kind joins, or why none can.
 * New agent offers an SSH host only where the server is reachable from it: a
 * server Console runs on this computer, or any server at a loopback address,
 * from no SSH host; one Console runs on a host, from that host only.
 */
export function emptyCategoryText(
  category: MachineCategory,
  server: Pick<SwitchServer, 'name' | 'url' | 'managed' | 'managementKind' | 'sshHost'>
): string {
  switch (category) {
    case 'cloud':
      return 'Your Switch Cloud device shows here once you create an agent with Switch Cloud as its run location.';
    case 'computer':
      if (runsOnThisComputer(server))
        return 'This computer joins when you run a managed agent on it.';
      return 'This computer joins when you run a managed agent on it, and another computer once it is enrolled with Add device.';
    case 'ssh-host':
      if (server.managed && server.managementKind === 'remote')
        return `${server.name} runs on ${server.sshHost}, so only that host can run its agents over SSH. It joins when you create an agent on it.`;
      if (server.managed || isLoopbackUrl(server.url))
        return `${server.name} runs on this computer and only this computer can reach it, so an SSH host cannot run its agents. To run agents on another computer, use a server it can reach.`;
      return 'An SSH host joins when you create an agent with it as the run location, and Switch Console sets its controller up.';
  }
}

/**
 * Why Add device is not offered for a server, or null where it is. A server
 * Console runs on this computer listens on loopback only, so no other device
 * could reach it to enroll, and asking it for a code would only be to refuse
 * it. Any other server is asked when the dialog opens (`enrollmentRefusal`).
 */
export function addDeviceRefusal(
  server: Pick<SwitchServer, 'name' | 'managed' | 'managementKind'>
): string | null {
  if (!runsOnThisComputer(server)) return null;
  return `${server.name} runs on this computer and only this computer can reach it, so no other device can be added. To run agents on other devices, use a server they can reach.`;
}

/**
 * What tells a device apart from others of its owner's with the same name,
 * most often one computer set up twice, where the one in use is this computer:
 * when it was last seen. Null for a name no other of `machines` has, for this
 * computer, and for a device online now.
 */
export function namesakeLabel(
  machine: OwnedMachine,
  machines: readonly OwnedMachine[],
  now: Date
): string | null {
  if (machine.local?.kind === 'this-computer' || machine.state === 'online') return null;
  const namesakes = machines.filter(
    (other) => other.state !== 'revoked' && other.name === machine.name
  ).length;
  if (namesakes < 2) return null;
  return machine.lastSeenAt ? `Last seen ${agoLabel(machine.lastSeenAt, now)}` : 'Never seen';
}

/** Which of the person's devices a list shows: Switch Cloud, or every other one. */
export type DeviceGroup = 'cloud' | 'others';

/**
 * The machines of `group`, by name: never this computer, which the page shows
 * with install and update, nor removed ones. Switch Cloud goes above this
 * computer and the others below it, the order the web dashboard uses.
 */
export function devicesIn(machines: readonly MachineDetail[], group: DeviceGroup): MachineDetail[] {
  return machines
    .filter(
      (machine) =>
        machine.state !== 'revoked' &&
        machine.local?.kind !== 'this-computer' &&
        isCloudMachine(machine) === (group === 'cloud')
    )
    .sort((a, b) => a.name.localeCompare(b.name));
}
