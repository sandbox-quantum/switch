import { ChatActivityStream } from "@switch-console/switch-client/client/activity-stream";
import { ChatStream, defaultBackoffMs } from "@switch-console/switch-client/client/chat-stream";
import { activityEventsPath, chatEventsPath } from "@switch-console/switch-client/client/chats-client";
import { ACTIVITY_UNAVAILABLE_TEXT } from "@switch-console/switch-client/contracts/activity";
import type {
  ChatMessage,
  ChatRemovalReason,
  ChatStreamState,
  ChatSummary,
} from "@switch-console/switch-client/contracts/chats";
import { AgentActivities } from "@switch-console/switch-client/stores/chat-activity-store";
import { type ChatsEvents, ChatsStore } from "@switch-console/switch-client/stores/chats-store";
import { DESIGN_ROOM_KIND } from "../config";
import { designs, isUnauthorized, openFeed, warn } from "../switch";
import { PlaygroundApp } from "./app";
import { DesignItems } from "./design-items";

/** The one Switch server the playground talks to, as the stores name servers. */
export const SERVER = "playground";

class Channel<T> {
  private readonly listeners = new Set<(data: T) => void>();
  on(listener: (data: T) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }
  emit(data: T): void {
    for (const listener of this.listeners) listener(data);
  }
}

const setTimer = (fn: () => void, ms: number) => {
  const timer = setTimeout(fn, ms);
  return () => clearTimeout(timer);
};

function bytesOf(base64: string): Uint8Array {
  return Uint8Array.from(atob(base64), (char) => char.charCodeAt(0));
}

export type Workspace = {
  chats: ChatsStore;
  activities: AgentActivities;
  items: DesignItems;
  app: PlaygroundApp;
  identity: { userId: string; tenantId: string };
  start: () => void;
  stop: () => void;
};

/**
 * The signed-in person's design rooms, kept live from Switch's chat and
 * activity feeds by the client library's stores, with each room's design.
 */
export function createWorkspace(identity: { userId: string; tenantId: string }): Workspace {
  const message = new Channel<{ serverId: string; message: ChatMessage }>();
  const summary = new Channel<{ serverId: string; chat: ChatSummary }>();
  const removed = new Channel<{ serverId: string; roomId: string; reason: ChatRemovalReason }>();
  const state = new Channel<{ serverId: string; state: ChatStreamState; detail: string | null }>();
  const reset = new Channel<{ serverId: string }>();
  const events: ChatsEvents = {
    onMessage: (cb) => message.on(cb),
    onSummary: (cb) => summary.on(cb),
    onRemoved: (cb) => removed.on(cb),
    onState: (cb) => state.on(cb),
    onReset: (cb) => reset.on(cb),
  };
  const items = new DesignItems();
  const app = new PlaygroundApp();

  const stream = new ChatStream({
    listChats: () => designs.listChats(),
    open: (after, signal) => openFeed(chatEventsPath(after, DESIGN_ROOM_KIND), signal),
    isUnauthorized,
    backoffMs: defaultBackoffMs,
    setTimer,
    warn,
    sink: {
      message: (each) => message.emit({ serverId: SERVER, message: each }),
      summary: (chat) => summary.emit({ serverId: SERVER, chat }),
      removed: (roomId, reason) => removed.emit({ serverId: SERVER, roomId, reason }),
      state: (each, detail) => state.emit({ serverId: SERVER, state: each, detail }),
      item: (item) => items.changed(item, stream.state.state === "live"),
      itemRemoved: (roomId, itemId) => items.removed(roomId, itemId),
    },
  });

  const chats: ChatsStore = new ChatsStore(
    {
      connect: async () => {
        stream.start();
        activityStream.start();
        activities.feedState(SERVER, activityStream.state.state, activityStream.state.detail);
        return stream.state;
      },
      disconnect: async () => {
        stream.stop();
        activityStream.stop();
      },
      list: () => designs.listChats(),
      listArchived: () => designs.listArchivedChats(),
      identity: async () => identity,
      timeline: () => ({
        messages: (roomId, beforeSeq, limit) => designs.fetchChatMessages(roomId, { beforeSeq, limit }),
        threadMessages: async (roomId, rootId, beforeSeq, limit) =>
          (
            await designs.fetchThreadMessages(roomId, rootId, {
              beforeSeq,
              limit: Math.min(200, Math.max(1, limit)),
            })
          ).messages,
        upload: (roomId, file) =>
          designs.uploadChatAttachment(roomId, {
            uploadId: file.uploadId,
            name: file.name,
            mimeType: file.mimeType,
            bytes: bytesOf(file.data),
          }),
        send: (roomId, input) => designs.sendChatMessage(roomId, input),
        press: (roomId, input) => designs.pressChatCard(roomId, input),
        newId: () => crypto.randomUUID(),
      }),
      rename: (_server, roomId, name) => designs.renameChat(roomId, name),
      archive: (_server, roomId) => designs.archiveChat(roomId),
      unarchive: (_server, roomId) => designs.unarchiveChat(roomId),
      delete: async () => {
        throw new Error("The playground does not delete designs; archive one instead.");
      },
      markRead: (_server, roomId, seq) => designs.markChatRead(roomId, seq),
      removeMember: (_server, roomId, userId) => designs.removeChatMember(roomId, userId),
      roomsChanged: async () => {},
    },
    events,
  );

  // Reasoning and full tool output stay with the agent's own session host,
  // which only Switch Console on that computer can ask; the web shows what
  // Switch's activity feed carries: turns, tools and requests.
  const activities: AgentActivities = new AgentActivities(
    {
      resolve: async () => ({
        kind: "unavailable",
        reason: "not-on-this-machine",
        message: ACTIVITY_UNAVAILABLE_TEXT["not-on-this-machine"],
      }),
      reasoning: async () => null,
      watchPlacements: () => () => {},
      roomActivity: (_server, roomId) => designs.fetchRoomActivity(roomId),
      roomMessages: (server, roomId) => chats.timelines.peek(server, roomId)?.messages ?? [],
      control: (input) => designs.sendChatControl(input.roomId, input),
      retrySupport: async () => "unknown",
      answerApproval: (input) => designs.answerChatApproval(input, input.answer),
    },
    sessionStorage,
  );

  const activityStream = new ChatActivityStream({
    open: (signal) => openFeed(activityEventsPath(DESIGN_ROOM_KIND), signal),
    isUnauthorized,
    backoffMs: defaultBackoffMs,
    setTimer,
    warn,
    sink: {
      activity: (item) => activities.applyItem(SERVER, item),
      approval: (approval) => activities.applyApproval(SERVER, approval),
      resync: () => activities.resync(SERVER),
      state: (each, detail) => activities.feedState(SERVER, each, detail),
    },
  });

  removed.on(({ roomId, reason }) => {
    if (reason === "access") activities.drop(SERVER, roomId);
  });

  return {
    chats,
    activities,
    items,
    app,
    identity,
    start: () => {
      void chats.connect(SERVER);
      void app.load();
    },
    stop: () => {
      void chats.connect(null);
      activities.drop(SERVER, null);
    },
  };
}
