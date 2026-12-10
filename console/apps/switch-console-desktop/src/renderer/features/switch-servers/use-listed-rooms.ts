import { computed } from "mobx";
import { chatsStore } from "@renderer/features/chats/stores/chats";
import { workspacesStore } from "@renderer/features/workspaces/workspaces-store";
import { useFeatureFlags } from "@renderer/lib/hooks/useFeatureFlags";
import type { RemoteRoomSummary } from "@shared/core/switch-servers/switch-servers";
import { isHiddenDirectChat, withConsoleGroupChats } from "./room-filters";
import { switchRoomsStore } from "./switch-rooms-store";
import { switchServersStore } from "./switch-servers-store";

function filterConsoleDirectChats(
  rooms: RemoteRoomSummary[],
  agentChatsOn: boolean,
): RemoteRoomSummary[] {
  return rooms.filter((room) => !isHiddenDirectChat(room, agentChatsOn));
}

/**
 * Without the Switch Console chats the user is not in: they cannot open one. Only
 * the chat list knows, and it follows the active workspace's server, so a chat
 * elsewhere is left out until that workspace is the active one.
 */
function withoutChatsYouAreNotIn(
  rooms: RemoteRoomSummary[],
  serverId: string | null,
): RemoteRoomSummary[] {
  const following = serverId !== null && chatsStore.serverId === serverId;
  return rooms.filter(
    (room) =>
      !room.isConsoleChat ||
      (following &&
        (chatsStore.chats.has(room.id) || chatsStore.unlisted.has(room.id))),
  );
}

/**
 * Rooms listed in the sidebar and on the Your Rooms page, without direct
 * chats (see `isHiddenDirectChat`) and, with agent_chats on, with the group
 * chats you are in. Bridged DMs and
 * multi-agent rooms stay visible.
 */
export function useListedRoomsInActiveScope(): RemoteRoomSummary[] {
  const flags = useFeatureFlags(switchServersStore.activeServerId);
  const serverId = switchServersStore.activeServerId;
  return computed(() =>
    withConsoleGroupChats(
      withoutChatsYouAreNotIn(
        filterConsoleDirectChats(
          switchRoomsStore.listedRoomsInActiveScope,
          flags.agent_chats,
        ),
        serverId,
      ),
      flags.agent_chats ? chatsStore.chats.values() : [],
    ),
  ).get();
}

/**
 * Whether the user is in the room themselves: owns or joined it, or it is one
 * of their chats. A room only their agent is in, or one they were taken out
 * of, is not.
 */
export function isYourRoom(roomId: string): boolean {
  return (
    !chatsStore.removed.has(roomId) &&
    (switchRoomsStore.isYourRoom(roomId) ||
      chatsStore.chats.has(roomId) ||
      chatsStore.unlisted.has(roomId))
  );
}

/** The listed rooms the user is in themselves (`isYourRoom`), as the sidebar's Rooms list shows. */
export function useYourRoomsInActiveScope(): RemoteRoomSummary[] {
  const listed = useListedRoomsInActiveScope();
  return computed(() => listed.filter((room) => isYourRoom(room.id))).get();
}

/**
 * Readable rooms in a workspace, without direct chats (see `isHiddenDirectChat`), with
 * the group chats you are in when it is the active workspace, which is the one
 * chats follow.
 */
export function useReadableRoomsInWorkspace(
  workspaceId: string | null,
): RemoteRoomSummary[] {
  return useRoomsInWorkspace(workspaceId, (id) =>
    switchRoomsStore.readableRoomsInWorkspace(id),
  );
}

/** {@link useReadableRoomsInWorkspace}, narrowed to the rooms the sidebar lists: yours. */
export function useListedRoomsInWorkspace(
  workspaceId: string | null,
): RemoteRoomSummary[] {
  return useRoomsInWorkspace(workspaceId, (id) =>
    switchRoomsStore.listedRoomsInWorkspace(id),
  );
}

function useRoomsInWorkspace(
  workspaceId: string | null,
  rooms: (workspaceId: string) => RemoteRoomSummary[],
): RemoteRoomSummary[] {
  const serverId = workspaceId && workspacesStore.serverIdFor(workspaceId);
  const flags = useFeatureFlags(serverId);
  if (workspaceId === null) return [];
  const active = workspaceId === workspacesStore.activeId;
  return withConsoleGroupChats(
    withoutChatsYouAreNotIn(
      filterConsoleDirectChats(rooms(workspaceId), flags.agent_chats),
      active ? serverId : null,
    ),
    flags.agent_chats && workspaceId === workspacesStore.activeId
      ? chatsStore.chats.values()
      : [],
  );
}
