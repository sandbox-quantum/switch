import { useQuery } from "@tanstack/react-query";
import { managementClient } from "./clients";
import { fetchWorkspaceDevices } from "./management";

export function useManagedAgent(agentId: string | null) {
  return useQuery({
    queryKey: ["managedAgent", agentId],
    // Picked from the person's managed agents rather than asked for by id: one
    // Switch does not run is absent from the list, where by id it is a 404.
    queryFn: async () =>
      (await managementClient.managedAgents()).find((managed) => managed.agent_id === agentId) ?? null,
    enabled: agentId !== null,
    staleTime: 5000,
    // Its machine's report changes on its own (it can't start, then it does),
    // so a page left open keeps up with it.
    refetchInterval: 15_000,
  });
}

/**
 * Someone else's agent as Switch runs it, to a workspace admin: who runs it
 * and where, from the workspace's list. How it runs is its owner's alone, so
 * no definition comes with it. Null when Switch does not run it.
 */
export function useWorkspaceManagedAgent(agentId: string | null) {
  return useQuery({
    queryKey: ["workspaceManagedAgent", agentId],
    queryFn: async () =>
      (await fetchWorkspaceDevices()).managed_agents.find((managed) => managed.agent_id === agentId) ?? null,
    enabled: agentId !== null,
    staleTime: 5000,
  });
}

export function useManagedAgentMachines() {
  return useQuery({
    queryKey: ["managedAgentMachines"],
    queryFn: () => managementClient.controllers(),
    staleTime: 10000,
  });
}

