import type { DirectoryAgent } from "@switch-console/switch-client/contracts/agents";
import { withPersonInRoom } from "@switch-console/switch-client/model/addressing";
import { config } from "../config";
import { navigate } from "../route";
import { agents, describe, designs } from "../switch";
import { SERVER, type Workspace } from "./workspace";

export type DesignPlan = {
  name: string;
  /** The first request, sent once the room is set up; null for none. */
  brief: string | null;
  designer: DirectoryAgent;
  /** Other agents in the room, answering when mentioned. */
  otherAgents: DirectoryAgent[];
  /** Other people in the room. */
  people: string[];
  /** Whether a message that names nobody goes to the designer; otherwise only to agents mentioned. */
  routeToDesigner: boolean;
};

/**
 * Lets people in on the room's agents the person owns, in this room only, as
 * the owner could in each agent's settings; another person's agent is left
 * as its owner set it.
 */
export async function letPeopleIn(roomId: string, userIds: string[], roomAgents: DirectoryAgent[], me: string): Promise<void> {
  for (const agent of roomAgents) {
    if (agent.ownerId !== me) continue;
    let policy = agent.addressingPolicy;
    for (const userId of userIds) policy = withPersonInRoom(policy, roomId, userId);
    if (policy !== agent.addressingPolicy) await agents.setAddressingPolicy(agent.id, policy);
  }
}

/** The configured designer, for starting a design with the defaults. */
export async function defaultDesigner(): Promise<DirectoryAgent> {
  return agents.agentNamed(config.designerAgent());
}

/**
 * Starts a design: a design room with its agents and people, messages that
 * name nobody routed as chosen, the people let in on the agents the person
 * owns, the design attached, and, when given, the first request sent.
 * Refuses, making no room, when an agent may not be added.
 */
export async function startDesign(workspace: Workspace, plan: DesignPlan): Promise<string> {
  const chat = await designs.createChat({
    agentIds: [plan.designer.id, ...plan.otherAgents.map((agent) => agent.id)],
    memberUserIds: plan.people,
    name: plan.name,
    requestId: crypto.randomUUID(),
    greeting: null,
    kind: "group",
  });
  workspace.chats.add(SERVER, chat);
  await Promise.all([
    workspace.items.setUp(chat.roomId, plan.name, plan.routeToDesigner ? plan.designer.id : null),
    letPeopleIn(chat.roomId, plan.people, [plan.designer, ...plan.otherAgents], workspace.identity.userId).catch((error: unknown) =>
      workspace.items.noteSetupProblem(
        chat.roomId,
        `The people you added may not be able to ask your agents for changes: letting them in failed (${describe(error)}).`,
      ),
    ),
  ]);
  if (plan.brief)
    workspace.chats.timelines.get(SERVER, chat.roomId).send({
      body: plan.brief,
      threadRootId: null,
      mentionAgentIds: [],
      mentionUserIds: [],
      mentionSpans: [],
      files: [],
      requestId: null,
    });
  navigate({ page: "design", roomId: chat.roomId });
  return chat.roomId;
}
