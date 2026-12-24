import { type MachineRest, type MachineAtRest, deviceRest } from "@switch-console/chat-ui/model/cloud-machine-state";
import { useQuery } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";
import type { AgentListEntry } from "@switch-console/switch-client/contracts/agents";
import { useAuth } from "../../data/AuthContext";
import { HOSTED_AGENTS } from "../../data/featureFlags";
import type {
  WorkspaceDevice,
  WorkspaceManagedAgent,
} from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import { providersQueryClient } from "../ai-providers/DeviceProviders";

const listCloudMachines = async () => (await managementClient.cloudMachines()).machines;

/** Often enough that a cloud device waking or going to sleep shows while the page is looked at. */
const CLOUD_REST_REFRESH_MS = 15_000;

/** How often an agent list is read again while agents are due back, and how long before one still offline is taken at its word. */
const BACK_REREAD_MS = 5_000;
const BACK_GIVE_UP_MS = 60_000;

/** Why a device rests, by its id and connection state (`deviceRest`). */
export type RestOf = (device: { id: string; state: string }) => MachineRest | null;

/**
 * Why each of the person's own Switch Cloud devices is not connected when
 * that is no trouble (asleep, put away, waking), from their cloud machines.
 * Null for anyone else's device, for every device while the machines are not
 * read (or could not be: it then reads as offline, as before), and where the
 * server runs no Switch Cloud. Kept in `providersQueryClient`, so any page
 * can ask, inside its provider or not.
 */
export function useCloudRests(): RestOf {
  const { capabilities } = useAuth();
  const hosted = capabilities.features[HOSTED_AGENTS] === true;
  const machines = useQuery(
    {
      queryKey: ["cloud-rests"],
      queryFn: listCloudMachines,
      enabled: hosted,
      refetchInterval: CLOUD_REST_REFRESH_MS,
    },
    providersQueryClient,
  );
  const listed = hosted ? machines.data : undefined;
  return useCallback((device) => deviceRest(device, listed, Date.now()), [listed]);
}

/**
 * Why an agent the list says is offline is away when that is no trouble: the
 * person's own Switch Cloud device it runs on is resting. Null for any other.
 */
export function agentRest(agent: Pick<AgentListEntry, "status" | "device">, restOf: RestOf): MachineRest | null {
  if (agent.status !== "offline" || agent.device === null || agent.device.removed) return null;
  return restOf({ id: agent.device.id, state: "offline" });
}

/**
 * Reads an agent list again once a resting device is back. The list said its
 * agents were offline while it rested, and nothing else reads it again, so
 * without this they read Offline until the page is reloaded. They connect a
 * few seconds after their device does: the list is read until none of them is
 * offline, or for a minute.
 */
export function useRereadWhenBack(
  agents: readonly Pick<AgentListEntry, "id" | "status" | "device">[],
  restOf: RestOf,
  reread: () => unknown,
): void {
  const rested = useRef(new Set<string>());
  const [due, setDue] = useState(false);
  useEffect(() => {
    let waiting = false;
    for (const agent of agents) {
      if (agentRest(agent, restOf) !== null) rested.current.add(agent.id);
      else if (agent.status !== "offline") rested.current.delete(agent.id);
      else if (rested.current.has(agent.id)) waiting = true;
    }
    setDue(waiting);
  }, [agents, restOf]);
  useEffect(() => {
    if (!due) return;
    void reread();
    const again = setInterval(() => void reread(), BACK_REREAD_MS);
    const giveUp = setTimeout(() => {
      rested.current.clear();
      setDue(false);
    }, BACK_GIVE_UP_MS);
    return () => {
      clearInterval(again);
      clearTimeout(giveUp);
    };
  }, [due, reread]);
}

/** Why a managed agent's device rests (`deviceRest`), by the device the workspace's list places it on. */
export function agentDeviceRest(agent: WorkspaceManagedAgent, restOf: RestOf): MachineRest | null {
  if (agent.controller_id === null || agent.controller_state === null) return null;
  return restOf({ id: agent.controller_id, state: agent.controller_state });
}

/**
 * `restOf`, told first by the devices the workspace's list carries: a Switch
 * Cloud device there says how its machine rests (`cloud_rest`) whoever's it
 * is, so another person's sleeping box reads asleep too. A device the list
 * says nothing of falls back to `restOf`, the person's own machines.
 */
export function withListedRests(
  devices: readonly Pick<WorkspaceDevice, "id" | "cloud_rest">[] | undefined,
  restOf: RestOf,
): RestOf {
  const listed = new Map<string, MachineAtRest>();
  for (const device of devices ?? []) if (device.cloud_rest !== null) listed.set(device.id, device.cloud_rest);
  return (device) => {
    const machine = listed.get(device.id);
    if (machine === undefined) return restOf(device);
    return deviceRest(device, [{ ...machine, controller_id: device.id }], Date.now());
  };
}
