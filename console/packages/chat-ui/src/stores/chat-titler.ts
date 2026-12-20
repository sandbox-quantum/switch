import type { ChatSummary } from '@switch-console/switch-client/contracts/chats';

export type ChatTitlerDeps = {
  title: (message: string) => Promise<string>;
  rename: (serverId: string, roomId: string, name: string) => Promise<void>;
  chat: (roomId: string) => ChatSummary | undefined;
  add: (serverId: string, chat: ChatSummary) => void;
  warn: (message: string, context: Record<string, unknown>) => void;
};

/**
 * Names a direct chat created here without a name from its first message.
 * It keeps the name each chat was created with, so a chat the list does not
 * hold yet (asked for from a page that has not read the list) is named all
 * the same; the list reads the new name from the server when it loads. A
 * failed title leaves the default name, with a warning in the log.
 */
export class ChatTitler {
  // shortcut: held in memory, so a reload before the first message keeps the default name; persist it if that matters.
  /** The name each untitled chat was created with, by room. */
  private readonly untitled = new Map<string, string>();

  constructor(private readonly deps: ChatTitlerDeps) {}

  created(chat: ChatSummary, named: boolean): void {
    if (!named && chat.channelType === 'direct') this.untitled.set(chat.roomId, chat.name);
  }

  async sent(serverId: string, roomId: string, body: string): Promise<void> {
    const created = this.untitled.get(roomId);
    if (!body.trim() || created === undefined) return;
    this.untitled.delete(roomId);
    const before = this.deps.chat(roomId)?.name ?? created;
    try {
      const title = await this.deps.title(body);
      const current = this.deps.chat(roomId)?.name ?? before;
      // Renamed by someone while the title was being written: theirs wins.
      if (current !== before || current === title) return;
      await this.deps.rename(serverId, roomId, title);
      const listed = this.deps.chat(roomId);
      if (listed) this.deps.add(serverId, { ...listed, name: title });
    } catch (error) {
      this.deps.warn('Could not name the chat from its first message; it keeps its default name.', {
        roomId,
        error: String(error),
      });
    }
  }
}
