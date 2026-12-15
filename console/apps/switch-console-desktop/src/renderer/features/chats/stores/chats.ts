import { configureFailures } from '@switch-console/chat-ui/model/failures';
import { ChatTitler } from '@switch-console/chat-ui/stores/chat-titler';
import { type ChatsEvents, ChatsStore } from '@switch-console/chat-ui/stores/chats-store';
import { reaction } from 'mobx';
import {
  cachedOwnAgents,
  isBuddyChat,
  lookUpChat,
  rememberedBuddy,
} from '@renderer/features/switch-buddy/buddy-chat';
import { switchRoomsStore } from '@renderer/features/switch-servers/switch-rooms-store';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { events, rpc } from '@renderer/lib/ipc';
import { queryClient } from '@renderer/lib/query-client';
import { log } from '@renderer/utils/logger';
import {
  chatMessageChannel,
  chatRemovedChannel,
  chatResetChannel,
  chatStreamStateChannel,
  chatSummaryChannel,
} from '@shared/core/chats/chatEvents';
import { consoleFailures } from '../chat-errors';
import { agentActivities } from './activities';
import { agentChatsFlag } from './agent-chats-flag';

configureFailures(consoleFailures);

/** The chats feed's events, from the typed renderer event bus. */
export function chatsEventsFrom(bus: {
  on: <T>(event: { name: string; _data?: T }, cb: (data: T) => void) => () => void;
}): ChatsEvents {
  return {
    onMessage: (cb) => bus.on(chatMessageChannel, cb),
    onSummary: (cb) => bus.on(chatSummaryChannel, cb),
    onRemoved: (cb) => bus.on(chatRemovedChannel, cb),
    onState: (cb) => bus.on(chatStreamStateChannel, cb),
    onReset: (cb) => bus.on(chatResetChannel, cb),
  };
}

/**
 * Whether a message sent in this chat goes to the person's own switch-buddy,
 * for its usage event. The chats list holds only the server it follows, and
 * nothing until it has loaded; a chat it doesn't hold is read from the server
 * (`lookUpChat`), and one that can't be read is `unknown`.
 */
async function sentToBuddy(serverId: string, roomId: string): Promise<'yes' | 'no' | 'unknown'> {
  const now = Date.now();
  const chat =
    (chatsStore.serverId === serverId ? chatsStore.chat(roomId) : undefined) ??
    (await lookUpChat(
      {
        list: (id) => rpc.chats.list(id),
        listArchived: (id) => rpc.chats.listArchived(id),
      },
      serverId,
      roomId,
      now
    ));
  if (!chat) return 'unknown';
  const buddy = isBuddyChat(
    chat,
    cachedOwnAgents(
      queryClient,
      serverId,
      workspacesStore.idOnServerInScope(serverId),
      switchServersStore.statusFor(serverId)?.user?.id ?? null
    ),
    rememberedBuddy(serverId, roomId, now)
  );
  return buddy ? 'yes' : 'no';
}

/** The app's chats store, following the workspace the window is scoped to. */
export const chatsStore = new ChatsStore(
  {
    connect: async (serverId) => {
      const state = await rpc.chats.connect(serverId);
      // A feed already down when this renderer (re)connects sends no change to hear.
      agentActivities.feedState(serverId, state.activity.state, state.activity.detail);
      return state;
    },
    disconnect: (serverId) => rpc.chats.disconnect(serverId),
    list: (serverId) => rpc.chats.list(serverId),
    listArchived: (serverId) => rpc.chats.listArchived(serverId),
    identity: (serverId) => rpc.chats.identity(serverId),
    timeline: (serverId) => ({
      messages: (roomId, beforeSeq, limit) =>
        rpc.chats.messages({ serverId, roomId, beforeSeq, limit }),
      threadMessages: (roomId, rootId, beforeSeq, limit) =>
        rpc.chats.threadMessages({ serverId, roomId, rootId, beforeSeq, limit }),
      upload: (roomId, file) => rpc.chats.upload({ serverId, roomId, ...file }),
      send: async (roomId, input) =>
        rpc.chats.send({
          serverId,
          roomId,
          ...input,
          toBuddy: await sentToBuddy(serverId, roomId),
        }),
      press: (roomId, input) => rpc.chats.press({ serverId, roomId, ...input }),
      toggleReaction: (roomId, messageId, emoji) =>
        rpc.chats.toggleReaction({ serverId, roomId, messageId, emoji }),
      newId: () => crypto.randomUUID(),
    }),
    rename: (serverId, roomId, name) => rpc.chats.rename(serverId, roomId, name),
    archive: (serverId, roomId) => rpc.chats.archive(serverId, roomId),
    unarchive: (serverId, roomId) => rpc.chats.unarchive(serverId, roomId),
    delete: (serverId, roomId) => rpc.chats.delete(serverId, roomId),
    removeMember: (serverId, roomId, userId) =>
      rpc.chats.removeMember({ serverId, roomId, userId }),
    markRead: (serverId, roomId, seq) =>
      rpc.chats.markRead({ serverId, roomId, seq }).catch((error: unknown) => {
        // The store tries again on the next read; the server's count returns with the next summary.
        log.warn('Could not save how far a chat has been read', {
          serverId,
          roomId,
          seq,
          error: String(error),
        });
        throw error;
      }),
    roomsChanged: () => switchRoomsStore.refreshRoomState(),
  },
  chatsEventsFrom(events)
);

chatsStore.follow(() => {
  const serverId = workspacesStore.activeServerId;
  const active = workspacesStore.active;
  if (!serverId || agentChatsFlag(serverId) !== true) return { serverId: null, key: null };
  // Signing out and in again, or as someone else, is a new key: the feed opens again for it.
  const userId = switchServersStore.statusFor(serverId)?.user?.id ?? null;
  return { serverId, key: active ? `${active.id}:${active.tenantId}:${userId}` : null };
});

// Server status is otherwise read again only on focus; until it is, the sidebar asks a server it thinks is down for no room names.
reaction(
  () => (chatsStore.streamState === 'live' ? chatsStore.serverId : null),
  (serverId) => {
    if (serverId && !switchServersStore.isConnected(serverId))
      void switchServersStore.refreshStatus(serverId);
  }
);

export const chatTitler = new ChatTitler({
  title: (message) => rpc.chats.title(message),
  rename: (serverId, roomId, name) => rpc.chats.rename(serverId, roomId, name),
  chat: (roomId) => chatsStore.chat(roomId),
  add: (serverId, chat) => chatsStore.add(serverId, chat),
  warn: (message, context) => log.warn(message, context),
});
