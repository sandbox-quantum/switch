import { useSkillRoomsTab } from "@switch-console/chat-ui/components/skill-rooms-tab";
import { ROOM_SKILL_LIMIT } from "@switch-console/chat-ui/model/room-skills";
import type { SkillDetail } from "@switch-console/switch-client/contracts/skills";
import { useNavigate } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { skillsClient } from "../../data/clients";
import { webFailures } from "../chats/webChatClient";

/**
 * The skill page's Rooms tab for `skill` (null while it loads), through the
 * gateway. Undefined from a server without skills on rooms.
 */
export function useWebSkillRoomsTab(skill: SkillDetail | null, onChanged: () => void) {
  const navigate = useNavigate();
  const { session } = useAuth();
  const id = skill?.id ?? "";
  return useSkillRoomsTab({
    skill: {
      id,
      title: skill?.title ?? "",
      slug: skill?.slug ?? "",
      shared: skill?.read_visibility === "public",
      hasScripts: skill?.has_scripts === true,
    },
    rooms: skill?.rooms,
    host: {
      scope: session?.tenant?.id ?? "",
      describe: (cause, fallback) => webFailures.describe(cause, fallback).headline,
      candidates: () => skillsClient.roomCandidates(id),
      attach: async (roomId) => {
        await skillsClient.attachToRoom(roomId, id);
      },
      detach: (roomId) => skillsClient.detachFromRoom(roomId, id),
      maxSkillsPerRoom: async () => (await skillsClient.limits()).max_skills_per_room ?? ROOM_SKILL_LIMIT,
      openRoom: (roomId) => navigate(`/chats/rooms/${encodeURIComponent(roomId)}?tab=resources`),
    },
    vocabulary: "device",
    // A kept copy, or one seen only to remove it, goes on no room.
    enabled: skill !== null && !skill.kept && !skill.hidden_by_sharing_off,
    onChanged,
  });
}
