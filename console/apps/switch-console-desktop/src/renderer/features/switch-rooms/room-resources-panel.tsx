import { RoomResources } from '@switch-console/chat-ui/components/room-resources-panel';
import { observer } from 'mobx-react-lite';
import { opensAsConsoleChat } from '@renderer/features/chats/console-chat-redirect';
import { chatsStore } from '@renderer/features/chats/stores/chats';
import { switchRoomsStore } from '@renderer/features/switch-servers/switch-rooms-store';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { administersWorkspaceById } from '@renderer/features/switch-servers/workspace-admin';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { roomTitle } from './room-labels';
import { useRoomDetail } from './room-participants';
import { useRoomSettingsHost } from './room-settings-host';

/**
 * What the room's agents are given to work with: attached references,
 * documents and packages, the documents its agents wrote here, and the rooms
 * it points at.
 */
export const RoomResourcesPanel = observer(function RoomResourcesPanel({
  roomId,
}: {
  roomId: string;
}) {
  const chat = chatsStore.chat(roomId);
  const workspaceId =
    switchRoomsStore.roomWorkspaceId(roomId) ?? (chat ? workspacesStore.activeId : null);
  const detail = useRoomDetail(workspaceId, roomId, true);
  const host = useRoomSettingsHost(workspaceId ?? '', roomId);
  if (workspaceId === null) {
    return (
      <div className="flex h-full items-center justify-center p-8 text-sm text-foreground-muted">
        This room’s workspace is still loading.
      </div>
    );
  }
  const room = detail.data ?? null;
  // A Console chat's members may read it but only its managers change it.
  const permissions =
    opensAsConsoleChat(roomId) && chat
      ? { canWrite: chat.canManage, canAttach: chat.canManage, canUnlink: chat.canManage }
      : room !== null
        ? switchRoomsStore.roomPermissions(workspaceId, room)
        : { canWrite: false, canAttach: false, canUnlink: false };
  const serverId = workspacesStore.serverIdFor(workspaceId);
  return (
    <RoomResources
      // A room of its own each time: no pick, error or dialog carries over.
      key={roomId}
      roomId={roomId}
      permissions={permissions}
      viewer={{
        id: serverId ? (switchServersStore.statusFor(serverId)?.user?.id ?? null) : null,
        isAdmin: administersWorkspaceById(workspaceId),
      }}
      host={host}
      skills={
        room !== null && room.canAttachSkills !== undefined
          ? {
              canAttach: room.canAttachSkills,
              roomName: roomTitle(room),
              readOnly: room.archived || room.frozen === true,
            }
          : undefined
      }
      skillsError={
        detail.isError
          ? {
              message: host.describe(detail.error, 'Could not read this room’s skills.'),
              retry: () => void detail.refetch(),
            }
          : undefined
      }
    />
  );
});
