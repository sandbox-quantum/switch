import { config } from "../config";
import { navigate } from "../route";
import { agents, designs } from "../switch";
import { SERVER, type Workspace } from "./workspace";

/**
 * Starts a design: a design room with the designer in it, every untagged
 * message routed to the designer, the design attached, and, when given, the
 * first request sent. Refuses, making no room, when the designer is missing
 * or may not be added.
 */
export async function startDesign(workspace: Workspace, name: string, firstMessage: string | null): Promise<string> {
  const designer = await agents.agentNamed(config.designerAgent());
  const chat = await designs.createChat({
    agentIds: [designer.id],
    name,
    requestId: crypto.randomUUID(),
    greeting: null,
    kind: "group",
  });
  workspace.chats.add(SERVER, chat);
  await workspace.items.setUp(chat.roomId, name, designer.id);
  if (firstMessage)
    workspace.chats.timelines.get(SERVER, chat.roomId).send({
      body: firstMessage,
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
