import type { MachineRest } from '@switch-console/chat-ui/model/cloud-machine-state';
import { useCloudMachines } from '@renderer/features/cloud-agents/use-cloud-agents';
import type { ManagedAgentView, ManagedMachine } from '@shared/core/managed-agents/managed-agents';
import { agentMachineRest, machineMayRest } from './managed-agent-state';

/**
 * Why each of `machines` on the server is not connected when that is no
 * trouble (`agentMachineRest`). The owner's cloud machines are read only while
 * one of them is a Switch Cloud machine that is not connected.
 */
export function useDeviceRests(
  serverId: string | null,
  machines: readonly Pick<ManagedMachine, 'kind' | 'state'>[] | null | undefined
): (machine: ManagedMachine | null) => MachineRest | null {
  const wanted = machines?.some(machineMayRest) ?? false;
  const cloud = useCloudMachines(wanted ? serverId : null);
  const listed = wanted ? (cloud.data ?? null) : null;
  return (machine) => agentMachineRest(machine, listed, Date.now());
}

/** `useDeviceRests` for the machines `agents` are placed on. */
export function useMachineRests(
  serverId: string | null,
  agents: readonly ManagedAgentView[] | null | undefined
): (machine: ManagedMachine | null) => MachineRest | null {
  return useDeviceRests(
    serverId,
    agents?.flatMap((agent) => (agent.machine ? [agent.machine] : []))
  );
}

/** `useMachineRests` for one agent. */
export function useMachineRest(agent: ManagedAgentView): MachineRest | null {
  return useMachineRests(agent.serverId, [agent])(agent.machine);
}
