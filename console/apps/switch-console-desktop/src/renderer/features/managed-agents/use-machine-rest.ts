import type { CloudMachineRest } from '@renderer/features/cloud-agents/cloud-machine-state';
import { useCloudMachines } from '@renderer/features/cloud-agents/use-cloud-agents';
import type { ManagedAgentView, ManagedMachine } from '@shared/core/managed-agents/managed-agents';
import { agentMachineRest, machineMayRest } from './managed-agent-state';

/**
 * Why each of `agents`' machines on the server is not connected when that is
 * no trouble (`agentMachineRest`). The owner's cloud machines are read only
 * while one of them is a Switch Cloud machine that is not connected.
 */
export function useMachineRests(
  serverId: string,
  agents: readonly ManagedAgentView[] | null | undefined
): (machine: ManagedMachine | null) => CloudMachineRest {
  const wanted = agents?.some((agent) => agent.machine && machineMayRest(agent.machine)) ?? false;
  const cloud = useCloudMachines(wanted ? serverId : null);
  const machines = wanted ? (cloud.data ?? null) : null;
  return (machine) => agentMachineRest(machine, machines, Date.now());
}

/** `useMachineRests` for one agent. */
export function useMachineRest(agent: ManagedAgentView): CloudMachineRest {
  return useMachineRests(agent.serverId, [agent])(agent.machine);
}
