import type { RoomSkillStatus } from '@switch-console/switch-client/contracts/skills';
import { OVER_COUNT_TEXT } from './room-skills';

export { OVER_COUNT_TEXT };

export type HostVocabularyWord = 'machine' | 'device';

export interface AgentRoomSkillPill {
  label: string;
  tone: 'neutral' | 'warning';
  strikeTitle: boolean;
}

export const SKILL_UNAVAILABLE_LINE =
  "Not sent: this skill couldn't be loaded. Its owner can open it to fix it.";

/**
 * Exact pill label and tone for each room-skill status on the agent's Skills
 * page. Always says "sent" / "not sent", never "active". Unknown statuses from
 * a newer server fall back to a neutral "Not sent" pill instead of throwing.
 */
export function agentRoomSkillStatusPill(
  status: RoomSkillStatus,
  hostWord: HostVocabularyWord
): AgentRoomSkillPill {
  switch (status) {
    case 'sent':
      return { label: 'Sent to the agent', tone: 'neutral', strikeTitle: false };
    case 'own_skill_same_name':
      return { label: 'Not sent · agent’s own skill wins', tone: 'neutral', strikeTitle: true };
    case 'room_skill_same_name':
      return { label: 'Not sent · same name in room', tone: 'neutral', strikeTitle: true };
    case 'device_needs_update':
      return { label: `Needs a ${hostWord} update`, tone: 'warning', strikeTitle: false };
    case 'device_problem':
      return {
        label: `Not sent · couldn’t be loaded on the ${hostWord}`,
        tone: 'warning',
        strikeTitle: false,
      };
    case 'over_count':
      return { label: 'Not sent · over room limit', tone: 'warning', strikeTitle: false };
    case 'skill_unavailable':
      return { label: 'Not sent · couldn’t be loaded', tone: 'warning', strikeTitle: false };
    case 'index_only':
      return { label: 'Available via read_skill', tone: 'neutral', strikeTitle: false };
    case 'owner_cannot_use':
      return { label: 'Not sent · owner can’t access', tone: 'neutral', strikeTitle: false };
    default:
      return { label: 'Not sent', tone: 'neutral', strikeTitle: false };
  }
}

/** Meta-line owner label: "Yours" for the signed-in user, else "By <name>" or "By a former member". */
export function agentRoomSkillOwnerLabel(
  owner: { id: string; name: string | null },
  viewerId: string | null
): string {
  if (viewerId !== null && owner.id === viewerId) return 'Yours';
  return `By ${owner.name || 'a former member'}`;
}

/** Whether every skill in a room card is `over_count` (shown as one card banner). */
export function isRoomOverCount(skills: readonly { status: RoomSkillStatus }[]): boolean {
  return skills.length > 0 && skills.every((skill) => skill.status === 'over_count');
}

/**
 * Optional explanatory third line under a room-skill row on the agent's Skills
 * page. Pass `roomBannerShown` true when the room card already displays the
 * whole-room `OVER_COUNT_TEXT` banner.
 */
export function agentRoomSkillDetailLine(params: {
  status: RoomSkillStatus;
  slug: string;
  roomName: string;
  agentName: string;
  roomBannerShown?: boolean;
}): string | null {
  switch (params.status) {
    case 'own_skill_same_name':
      return `Not sent in #${params.roomName} because ${params.agentName} has its own ${params.slug} skill attached above.`;
    case 'room_skill_same_name':
      return `Not sent in #${params.roomName} because another skill named ${params.slug} was attached there earlier.`;
    case 'skill_unavailable':
      return SKILL_UNAVAILABLE_LINE;
    case 'over_count':
      return params.roomBannerShown ? null : OVER_COUNT_TEXT;
    default:
      return null;
  }
}
