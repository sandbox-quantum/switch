import { useSkillRoomsTab } from '@switch-console/chat-ui/components/skill-rooms-tab';
import { ROOM_SKILL_LIMIT } from '@switch-console/chat-ui/model/room-skills';
import { useQueryClient } from '@tanstack/react-query';
import { openRoom } from '@renderer/features/switch-rooms/open-room';
import { roomTabStore } from '@renderer/features/switch-rooms/room-tab-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { LibrarySkillDetail } from '@shared/core/switch-servers/skills';
import { invalidateSkills } from './skill-queries';

/**
 * The skill page's Rooms tab for `skill` (undefined while it loads), through
 * the main process. Undefined from a server without skills on rooms.
 */
export function useConsoleSkillRoomsTab(
  workspaceId: string,
  skill: LibrarySkillDetail | undefined
) {
  const queryClient = useQueryClient();
  return useSkillRoomsTab({
    skill: {
      id: skill?.id ?? '',
      title: skill?.title ?? '',
      slug: skill?.slug ?? '',
      shared: skill?.readVisibility === 'public',
      hasScripts: skill?.hasScripts ?? false,
    },
    rooms: skill?.rooms,
    host: {
      scope: workspaceId,
      describe: failureText,
      candidates: () =>
        rpc.workspaces.listSkillRoomCandidates({ workspaceId, skillId: skill?.id ?? '' }),
      attach: async (roomId) => {
        await rpc.workspaces.attachRoomSkill({ workspaceId, roomId, skillId: skill?.id ?? '' });
      },
      detach: (roomId) =>
        rpc.workspaces.detachRoomSkill({ workspaceId, roomId, skillId: skill?.id ?? '' }),
      openRoom: (roomId) => {
        roomTabStore.setTab(roomId, 'resources');
        void openRoom(roomId);
      },
      maxSkillsPerRoom: async () =>
        (await rpc.workspaces.getSkillLimits({ workspaceId })).maxSkillsPerRoom ?? ROOM_SKILL_LIMIT,
    },
    vocabulary: 'machine',
    // A kept copy, or one seen only to remove it, goes on no room.
    enabled: skill !== undefined && skill.kept === null && !skill.hiddenBySharingOff,
    onChanged: () => void invalidateSkills(queryClient, workspaceId),
  });
}
