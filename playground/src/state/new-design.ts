import type { DirectoryAgent } from "@switch-console/switch-client/contracts/agents";
import { withPersonInRoom } from "@switch-console/switch-client/model/addressing";
import { NEW_DESIGN_ACTION, PLUGIN_SLUG } from "../config";
import { navigate } from "../route";
import { agents, plugins } from "../switch";
import { SERVER, type Workspace } from "./workspace";

export type DesignPlan = {
  name: string;
  /** The first request, sent once the room is set up; null for none. */
  brief: string | null;
  designer: DirectoryAgent;
  /** Other agents in the room, answering when mentioned. */
  otherAgents: DirectoryAgent[];
  /** Other people in the room, by user id. */
  people: string[];
  /** Whether a message that names nobody goes to the designer; otherwise only to agents mentioned. */
  routeToDesigner: boolean;
};

/**
 * Lets people in on the room's agents the person owns, in this room only, as
 * the owner could in each agent's settings; another person's agent is left
 * as its owner set it. For people invited to a design once it exists; a new
 * design's own people are let in by the action that makes it.
 */
export async function letPeopleIn(roomId: string, userIds: string[], roomAgents: DirectoryAgent[], me: string): Promise<void> {
  for (const agent of roomAgents) {
    if (agent.ownerId !== me) continue;
    let policy = agent.addressingPolicy;
    for (const userId of userIds) policy = withPersonInRoom(policy, roomId, userId);
    if (policy !== agent.addressingPolicy) await agents.setAddressingPolicy(agent.id, policy);
  }
}

/** The app's default designer, for starting a design with the defaults. */
export async function defaultDesigner(workspace: Workspace): Promise<DirectoryAgent> {
  const name = workspace.plugin.defaultDesigner;
  if (name === null)
    throw new Error(workspace.plugin.error ?? "The playground plug-in names no default designer; pick one in New design.");
  return agents.agentNamed(name);
}

/**
 * Starts a design with the playground's `new-design` action, in one call:
 * Switch makes the room with its agents and people, routes messages that
 * name nobody as chosen, attaches the design, lets the people in on the
 * person's agents and sends the brief, or makes nothing at all.
 */
export async function startDesign(workspace: Workspace, plan: DesignPlan): Promise<string> {
  const { rooms } = await plugins.runAction(PLUGIN_SLUG, NEW_DESIGN_ACTION, {
    name: plan.name,
    designer: plan.designer.name,
    other_agents: plan.otherAgents.map((agent) => agent.name),
    people: plan.people,
    route_to_designer: plan.routeToDesigner,
    ...(plan.brief ? { brief: plan.brief } : {}),
  });
  const room = rooms[0];
  if (room === undefined) throw new Error("Switch ran the action but made no room.");
  workspace.chats.add(SERVER, room);
  void workspace.items.load(room.roomId);
  void workspace.items.loadRouting(room.roomId);
  navigate({ page: "design", roomId: room.roomId });
  return room.roomId;
}
