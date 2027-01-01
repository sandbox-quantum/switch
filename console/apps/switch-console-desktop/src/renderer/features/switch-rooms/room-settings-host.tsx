import type { RoomSettingsHost } from '@switch-console/chat-ui/contracts/room-settings';
import { ROOM_SKILL_LIMIT } from '@switch-console/chat-ui/model/room-skills';
import type { RoomRole } from '@switch-console/switch-client/contracts/room-settings';
import { useQueryClient } from '@tanstack/react-query';
import { chatsStore } from '@renderer/features/chats/stores/chats';
import { skillOwnerName } from '@renderer/features/library/skill-sharing-model';
import { refreshSidebarRoomState } from '@renderer/features/sidebar/sidebar-tree-data';
import { navigateHome } from '@renderer/features/switch-servers/home-target';
import { switchRoomsStore } from '@renderer/features/switch-servers/switch-rooms-store';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { bridgePlatformLabel } from '@renderer/lib/components/bridge-platform';
import { openContentLink } from '@renderer/lib/content-link';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { MarkdownRenderer } from '@renderer/lib/ui/markdown-renderer';
import type { RemoteRoomDetail } from '@shared/core/switch-servers/switch-servers';
import { invalidateSkills } from '../library/skill-queries';
import { roomTitle } from './room-labels';
import { roomDetailKey } from './room-participants';

function CompactMarkdown({ content }: { content: string }) {
  return <MarkdownRenderer content={content} variant="compact" />;
}

/**
 * One room's settings and resources reached through the main process, each
 * answer written back under {@link roomDetailKey} so every panel reading the
 * room shows what was stored, and the sidebar and chat list refreshed where
 * the change shows there.
 */
export function useRoomSettingsHost(workspaceId: string, roomId: string): RoomSettingsHost {
  const queryClient = useQueryClient();
  const { navigate } = useNavigate();
  const showDeleteRoomModal = useShowModal('deleteRoomModal');
  const key = roomDetailKey(workspaceId, roomId);
  const store = (room: RemoteRoomDetail) => {
    queryClient.setQueryData(key, room);
    return room;
  };
  const storeRoles = (roles: RoomRole[]) =>
    queryClient.setQueryData<RemoteRoomDetail>(key, (current) =>
      current ? { ...current, roles } : current
    );
  const libraryServerId = workspacesStore.serverIdFor(workspaceId);
  return {
    scope: workspaceId,
    describe: failureText,
    updateRoom: async (changes) => {
      const updated = store(await rpc.workspaces.updateRoom({ workspaceId, roomId, ...changes }));
      // The name shows in the sidebar, the room lists and the chat's title.
      if (changes.name !== undefined) {
        void refreshSidebarRoomState(true);
        void chatsStore.refreshSummaries();
      } else if (changes.readVisibility !== undefined) {
        void refreshSidebarRoomState(true);
      }
      return updated;
    },
    syncRoomName: async () => {
      const updated = store(await rpc.workspaces.syncRoomName({ workspaceId, roomId }));
      void refreshSidebarRoomState(true);
      void chatsStore.refreshSummaries();
      return updated;
    },
    claimOwnership: async () => {
      const updated = store(await rpc.workspaces.claimRoomOwnership({ workspaceId, roomId }));
      await switchRoomsStore.refreshRoomState();
      void refreshSidebarRoomState(true);
      return updated;
    },
    setAgentRoomSettings: async (agentId, settings) =>
      store(await rpc.workspaces.setRoomAgentSettings({ workspaceId, roomId, agentId, settings })),
    setGroup: async (groupId) => {
      const updated = store(await rpc.workspaces.setRoomGroup({ workspaceId, roomId, groupId }));
      void refreshSidebarRoomState(true);
      return updated;
    },
    setArchived: async (archived) => {
      const updated = store(
        await rpc.workspaces.setRoomArchived({ workspaceId, roomId, archived })
      );
      await switchRoomsStore.refreshRoomState();
      void refreshSidebarRoomState(true);
      void queryClient.invalidateQueries({ queryKey: ['archived-rooms', workspaceId] });
      return updated;
    },
    setRouting: async (change) => {
      const updated = await rpc.workspaces.setRoomRouting({ workspaceId, roomId, change });
      queryClient.setQueryData<RemoteRoomDetail>(key, (current) =>
        current?.routing ? { ...current, routing: { ...current.routing, ...updated } } : current
      );
    },
    setTriageAgent: async (agentId) => {
      const updated = await rpc.workspaces.setRoomTriageAgent({ workspaceId, roomId, agentId });
      queryClient.setQueryData<RemoteRoomDetail>(key, (current) =>
        current?.routing ? { ...current, routing: { ...current.routing, ...updated } } : current
      );
    },
    createRole: async (role) => {
      storeRoles(await rpc.workspaces.createRoomRole({ workspaceId, roomId, role }));
    },
    updateRole: async (name, changes) => {
      storeRoles(await rpc.workspaces.updateRoomRole({ workspaceId, roomId, name, ...changes }));
    },
    deleteRole: async (name) => {
      storeRoles(await rpc.workspaces.deleteRoomRole({ workspaceId, roomId, name }));
    },
    listGroups: () => rpc.workspaces.listRoomGroups(workspaceId),
    listSchedules: () => rpc.workspaces.listRoomSchedules({ workspaceId, roomId }),
    createSchedule: (draft) => rpc.workspaces.createRoomSchedule({ workspaceId, roomId, draft }),
    updateSchedule: (scheduleId, draft) =>
      rpc.workspaces.updateRoomSchedule({ workspaceId, roomId, scheduleId, draft }),
    setSchedulePaused: (scheduleId, paused) =>
      rpc.workspaces.setRoomSchedulePaused({ workspaceId, roomId, scheduleId, paused }),
    deleteSchedule: (scheduleId) =>
      rpc.workspaces.deleteRoomSchedule({ workspaceId, roomId, scheduleId }),
    listResources: (kind) => rpc.workspaces.listRoomResources({ workspaceId, roomId, kind }),
    listLibrary: (kind) => rpc.workspaces.listLibrary({ workspaceId, kind }),
    setResourceAttached: (kind, resourceId, attached) =>
      rpc.workspaces.setRoomResourceAttached({ workspaceId, roomId, kind, resourceId, attached }),
    getDocument: (documentId) =>
      rpc.workspaces.getRoomDocument({ workspaceId, roomId, documentId }),
    listLinkedRooms: () => rpc.workspaces.listLinkedRooms({ workspaceId, roomId }),
    addLinkedRoom: (targetRoomId, label) =>
      rpc.workspaces.addLinkedRoom({ workspaceId, roomId, targetRoomId, label }),
    removeLinkedRoom: (targetRoomId) =>
      rpc.workspaces.removeLinkedRoom({ workspaceId, roomId, targetRoomId }),
    linkableRooms: () => switchRoomsStore.readableRoomsInWorkspace(workspaceId),
    openRoom: (target) => navigate('room', { roomId: target }),
    openLink: openContentLink,
    openLibraryItem:
      libraryServerId !== null
        ? (kind, itemId) => navigate('libraryItem', { serverId: libraryServerId, kind, itemId })
        : null,
    requestDelete: (room) =>
      showDeleteRoomModal({
        workspaceId,
        roomId,
        roomName: roomTitle(room),
        // The page this is on is the deleted room's own, so staying would
        // leave a settings form for something that no longer exists.
        onSuccess: () => navigateHome(),
      }),
    platformLabel: bridgePlatformLabel,
    Markdown: CompactMarkdown,
    roomSkills: {
      list: () => rpc.workspaces.listRoomSkills({ workspaceId, roomId }),
      // The skill's page, the Library's counts and agents' room skills change
      // with it, not just this room's list.
      attach: async (skillId) => {
        const attached = await rpc.workspaces.attachRoomSkill({ workspaceId, roomId, skillId });
        void invalidateSkills(queryClient, workspaceId);
        return attached;
      },
      detach: async (skillId) => {
        await rpc.workspaces.detachRoomSkill({ workspaceId, roomId, skillId });
        void invalidateSkills(queryClient, workspaceId);
      },
      library: async () => {
        const viewerId =
          libraryServerId !== null
            ? (switchServersStore.statusFor(libraryServerId)?.user?.id ?? null)
            : null;
        return (await rpc.workspaces.listSkills({ workspaceId, scope: 'all', includeKept: true }))
          .filter((skill) => !skill.hiddenBySharingOff)
          .map((skill) => ({
            id: skill.id,
            slug: skill.slug,
            title: skill.title || skill.slug,
            ownerName: skillOwnerName(skill),
            mine: skill.ownerId === viewerId,
            shared: skill.readVisibility === 'public',
            hasScripts: skill.hasScripts,
            kept: skill.kept !== null,
            updatedAt: skill.updatedAt,
          }));
      },
      openSkill: (skillId) => {
        if (libraryServerId !== null) {
          navigate('library', { serverId: libraryServerId, kind: 'skills', skillId });
        }
      },
      vocabulary: 'machine',
      maxSkillsPerRoom: async () =>
        (await rpc.workspaces.getSkillLimits({ workspaceId })).maxSkillsPerRoom ?? ROOM_SKILL_LIMIT,
    },
  };
}
