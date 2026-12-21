import type { RoomSkill, RoomSkillReach } from '@switch-console/switch-client/contracts/skills';
import { listedNames, type SkillAttachVocabulary } from './skill-attach-picker';

/** The most skills one room may hold; the server refuses past it. */
export const ROOM_SKILL_LIMIT = 16;

export const ROOM_SKILL_LIMIT_TEXT = `This room has ${ROOM_SKILL_LIMIT} skills, the most it can have; remove one first.`;

/** Past either of an agent's room-skill limits (rooms, or skills from rooms). */
export const OVER_COUNT_TEXT =
  'Not sent · past this agent’s room-skill limit; its most recently used rooms come first';

const nameOf = (reach: RoomSkillReach) => reach.display_name || reach.agent_name;

/**
 * The room row's reach line, as parts joined with " · ". A status comes only
 * for the viewer's own agents (the server sends none for anyone else's);
 * other people's agents are counted, never described, and a device that needs
 * an update is named for any agent. Empty when there is nothing to say: every
 * one of the viewer's agents got it and nobody else is there.
 */
export function roomSkillReachLine(skill: RoomSkill, vocabulary: SkillAttachVocabulary): string[] {
  const own = skill.reach.filter((reach) => reach.status !== null);
  const others = skill.reach.filter((reach) => reach.status === null);
  const withStatus = (status: RoomSkillReach['status']) =>
    own.filter((reach) => reach.status === status).map(nameOf);
  const parts: string[] = [];

  const sent = withStatus('sent').length;
  if (sent > 0 && sent < own.length) parts.push(`Sent to ${sent} of your ${own.length} agents`);

  const updating = skill.reach.filter((reach) => reach.device_needs_update).map(nameOf);
  if (updating.length > 0) {
    parts.push(
      `${listedNames(updating)} ${updating.length === 1 ? 'needs' : 'need'} a ${vocabulary} update`
    );
  }
  const problem = withStatus('device_problem');
  if (problem.length > 0) {
    parts.push(`${listedNames(problem)} — Not sent · couldn’t be loaded on the ${vocabulary}`);
  }
  const ownSkill = withStatus('own_skill_same_name');
  if (ownSkill.length > 0) {
    parts.push(
      `${listedNames(ownSkill)} ${ownSkill.length === 1 ? 'uses its' : 'use their'} own ${skill.name} skill`
    );
  }
  if (withStatus('room_skill_same_name').length > 0) {
    parts.push(`Not sent — another skill in this room uses ${skill.name}`);
  }
  const over = withStatus('over_count');
  if (over.length > 0) parts.push(`${listedNames(over)} — ${OVER_COUNT_TEXT}`);
  if (withStatus('skill_unavailable').length > 0) {
    parts.push("Not sent: this skill couldn't be loaded. Its owner can open it to fix it.");
  }
  const indexOnly = withStatus('index_only');
  if (indexOnly.length > 0) parts.push(`Available via read_skill for ${listedNames(indexOnly)}`);
  const ownerCannot = withStatus('owner_cannot_use');
  if (ownerCannot.length > 0 && !skill.only_owner_agents) {
    parts.push(`Not sent to ${listedNames(ownerCannot)} (owner cannot read this skill)`);
  }

  if (others.length > 0 && !skill.only_owner_agents) {
    parts.push(
      others.length === 1
        ? '1 other person’s agent · its owner sees whether it was sent'
        : `${others.length} other people’s agents · their owners see whether it was sent`
    );
  }
  return parts;
}

/** A skill the viewer may put on a room: their own, or one shared with the workspace. */
export type RoomSkillChoice = {
  id: string;
  slug: string;
  title: string;
  ownerName: string | null;
  mine: boolean;
  shared: boolean;
  hasScripts: boolean;
  /** A copy kept after its owner stopped sharing it: never attachable to a room. */
  kept: boolean;
  updatedAt: string;
};

export type GroupedRoomSkillChoices = {
  ready: RoomSkillChoice[];
  /** Private, or with scripts: attachable after a look. */
  caveat: RoomSkillChoice[];
  blocked: { choice: RoomSkillChoice; reason: string }[];
};

/**
 * The Attach dialog's list, less what is already on the room: shared skills
 * without scripts first, then private ones and those with scripts, then what
 * can't go on (a short name the room already has, a kept copy).
 */
export function groupRoomSkillChoices(
  choices: readonly RoomSkillChoice[],
  attached: readonly RoomSkill[],
  query: string
): GroupedRoomSkillChoices {
  const onRoom = new Set(attached.map((skill) => skill.id));
  const names = new Set(attached.map((skill) => skill.name));
  const needle = query.trim().toLowerCase();
  const grouped: GroupedRoomSkillChoices = { ready: [], caveat: [], blocked: [] };
  for (const choice of choices) {
    if (onRoom.has(choice.id)) continue;
    if (
      needle !== '' &&
      ![choice.title, choice.slug, choice.ownerName ?? ''].some((text) =>
        text.toLowerCase().includes(needle)
      )
    ) {
      continue;
    }
    if (choice.kept) {
      grouped.blocked.push({ choice, reason: "Kept copies can't be attached to rooms" });
    } else if (names.has(choice.slug)) {
      grouped.blocked.push({
        choice,
        reason: `Same short name (${choice.slug}) as a skill already in this room`,
      });
    } else if (!choice.shared || choice.hasScripts) {
      grouped.caveat.push(choice);
    } else {
      grouped.ready.push(choice);
    }
  }
  return grouped;
}

/** The detail under a choice's name in the Attach dialog. */
export function roomSkillChoiceDetail(choice: RoomSkillChoice, updated: string): string {
  if (choice.mine && !choice.shared) {
    return choice.hasScripts
      ? 'Only your agents in this room · includes scripts'
      : `Only your agents in this room · updated ${updated}`;
  }
  const who = choice.mine ? 'Yours' : `By ${choice.ownerName ?? 'someone who left'}`;
  return choice.hasScripts ? `${who} · includes scripts` : `${who} · updated ${updated}`;
}

/** The amber notices under the Attach dialog's list for what is picked and who is in the room. */
export function roomSkillAttachNotices(
  picked: readonly RoomSkillChoice[],
  needUpdate: readonly string[],
  vocabulary: SkillAttachVocabulary
): string[] {
  const notices: string[] = [];
  if (picked.some((choice) => !choice.shared)) {
    notices.push(
      "Private skills are sent only to your own agents in this room. Other people here won't see them."
    );
  }
  if (picked.some((choice) => choice.hasScripts)) {
    notices.push(
      'Includes scripts that agents in this room can run under their normal permission rules.'
    );
  }
  if (needUpdate.length > 0) {
    notices.push(
      `${listedNames(needUpdate)} ${needUpdate.length === 1 ? 'needs' : 'need'} a ${vocabulary} update before ${needUpdate.length === 1 ? 'it can' : 'they can'} use room skills.`
    );
  }
  return notices;
}

/** The agents in the room whose device needs an update, by name, from what its skills say. */
export function roomAgentsNeedingUpdate(skills: readonly RoomSkill[]): string[] {
  const names = new Map<string, string>();
  for (const skill of skills) {
    for (const reach of skill.reach) {
      if (reach.device_needs_update) names.set(reach.agent_id, nameOf(reach));
    }
  }
  return [...names.values()];
}

const roomsWord = (count: number) => (count === 1 ? '1 room' : `${count} rooms`);

/** Added to "Make private?" for a skill on rooms; null when it is on none. */
export function unshareRoomsText(rooms: number | null | undefined): string | null {
  return rooms
    ? `Used in ${roomsWord(rooms)}. Other people's agents in those rooms will lose this skill at their next session reload; your own agents there will keep it.`
    : null;
}

/** Added to "Delete?" for a skill on rooms; null when it is on none. */
export function deleteRoomsText(rooms: number | null | undefined): string | null {
  return rooms
    ? `Also attached to ${roomsWord(rooms)}. Every agent in those rooms will lose this skill at its next session reload.`
    : null;
}

/** Added to a workspace admin's "Delete for everyone?"; null when it is on no room. */
export function removalRoomsText(
  agentsWord: string,
  rooms: number | null | undefined
): string | null {
  return rooms ? `Attached to ${agentsWord} and ${roomsWord(rooms)}.` : null;
}
