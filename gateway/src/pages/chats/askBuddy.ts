import { focusComposerWhenOpened } from "@switch-console/chat-ui/components/chat-composer";
import { introduceChat } from "@switch-console/chat-ui/components/chat-entrance";
import { webChatsClient } from "./webChatClient";
import type { WebChats } from "./webChats";
import { WEB_SERVER_ID } from "./webServer";

/**
 * Starts a new chat with switch-buddy, `text` its first message, as Console's
 * Home does, and gives its room. The message goes through the chat's own
 * timeline, so it shows there as sending and a failed send stays with Retry.
 * Raises when the chat cannot be made, before anything is sent.
 */
export async function askBuddy(
  web: WebChats,
  buddyId: string,
  text: string,
  options?: { title?: string | null },
): Promise<string> {
  const explicitTitle = options?.title?.trim() || null;
  const chat = await webChatsClient.createChat({
    agentIds: [buddyId],
    name: explicitTitle,
    requestId: crypto.randomUUID(),
    greeting: null,
  });
  web.chats.add(WEB_SERVER_ID, chat);
  web.titler.created(chat, explicitTitle !== null);
  web.chats.timelines.get(WEB_SERVER_ID, chat.roomId).send({
    body: text,
    threadRootId: null,
    mentionAgentIds: [],
    mentionUserIds: [],
    mentionSpans: [],
    files: [],
    requestId: null,
  });
  if (!explicitTitle) {
    void web.titler.sent(WEB_SERVER_ID, chat.roomId, text);
  }
  focusComposerWhenOpened(chat.roomId);
  // Your message slides in as the chat opens, and the buddy's answer when it comes.
  introduceChat(chat.roomId, "own-and-agent");
  return chat.roomId;
}

/** Where switch-buddy's chat `roomId` opens. */
export function buddyChatPath(buddyId: string, roomId: string): string {
  return `/chats/agents/${encodeURIComponent(buddyId)}?chat=${encodeURIComponent(roomId)}`;
}
