import type { AddressingPolicyHost } from "@switch-console/chat-ui/components/addressing-policy-setting";
import { useAgents, useAllExternalUsers, useBridges, useMyIdentities, useRoomGroups, useRooms } from "../../data/hooks";

/**
 * What an addressing rule can name, for the shared addressing control, and
 * what of it could not be loaded, said rather than offered empty.
 * `forOwner`: the signed-in person is the agent's owner, so the apps they have
 * no account on are the ones where a rule naming the owner admits nobody.
 */
export function useAddressingChoices(
  forOwner: boolean,
): Omit<AddressingPolicyHost, "canWiden" | "onOpenMessagingApps" | "save"> & { loadErrors: string[] } {
  const rooms = useRooms();
  const groups = useRoomGroups();
  const agents = useAgents();
  const users = useAllExternalUsers();
  const bridges = useBridges();
  const identities = useMyIdentities();
  const loadErrors = (
    [
      ["the rooms", rooms.error],
      ["the room groups", groups.error],
      ["the agents", agents.error],
      ["the people on messaging apps", users.error],
    ] as const
  ).flatMap(([what, error]) => (error === null ? [] : [`Couldn't load ${what} to choose from: ${error}`]));
  const linked = identities.data;
  return {
    rooms: (rooms.data ?? []).map((room) => ({ id: room.id, label: room.name })),
    roomGroups: (groups.data ?? []).map((group) => ({ id: group.id, label: group.name })),
    users: (users.data ?? []).map((person) => ({ id: person.id, label: person.external_username })),
    agents: (agents.data ?? []).map((agent) => ({ id: agent.id, label: agent.name })),
    choicesLoaded: rooms.data !== null && users.data !== null && agents.data !== null,
    unlinkedApps:
      !forOwner || bridges.data === null || linked === null
        ? null
        : bridges.data
            .filter((bridge) => !linked.some((identity) => identity.bridge_id === bridge.bridge_id))
            .map((bridge) => bridge.display_name),
    loadErrors,
  };
}
