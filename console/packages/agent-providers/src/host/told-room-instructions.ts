import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { z } from 'zod';
import { replaceOwner } from './ownership-lock';

const FILE = 'room-instructions.json';

const recordSchema = z.strictObject({
  rooms: z.record(z.string(), z.string()),
  /** The room skills told, per room, as `roomSkillsText` writes them; absent from an older record. */
  skills: z.record(z.string(), z.string()).optional(),
});

/** What a conversation has been told of its rooms: their instructions and their skills. */
export type ToldRooms = { rooms: Record<string, string>; skills: Record<string, string> };

/**
 * The room instructions a session's conversation has been told, per room, as
 * the text it was told ('' for a room that has none).
 *
 * A room's instructions reach an agent in `connect_to_room`'s answer, but a
 * session its controller started for a room message is placed in the room
 * without that call, and can answer without ever making it. So the host tells
 * the conversation a room's instructions with its first message from the
 * room, and again with the next one after they change. This record is how it
 * knows, across restarts of its host; a fresh conversation starts it empty.
 */
export async function readToldRoomInstructions(root: string): Promise<ToldRooms> {
  try {
    const record = recordSchema.parse(JSON.parse(await readFile(join(root, FILE), 'utf8')));
    return { rooms: record.rooms, skills: record.skills ?? {} };
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return { rooms: {}, skills: {} };
    throw error;
  }
}

export async function recordToldRoomInstructions(root: string, told: ToldRooms): Promise<void> {
  await replaceOwner(join(root, FILE), { rooms: told.rooms, skills: told.skills });
}

/** A room skill as `connect_to_room` lists it for the calling agent. */
export type RoomSkillEntry = { name: string; description: string; yours_instead?: boolean };

const INSTALLED = ' (installed)';

/**
 * The room's skills this agent gets, one line each, as it is told them; ''
 * for none. One it has its own skill of that name for (`yours_instead`) is
 * left out: its own is the one it uses. One the session has on disk
 * (`installed`, by name) is marked so, since it is already among the
 * session's own skills and is not a second copy.
 */
export function roomSkillsText(
  skills: readonly RoomSkillEntry[],
  installed: ReadonlySet<string> = new Set()
): RoomSkillsText {
  const listed = skills.filter((skill) => !skill.yours_instead);
  const text = listed
    .map((skill) => {
      const description = skill.description.replace(/\s+/g, ' ').trim();
      const line = description ? `- ${skill.name}: ${description}` : `- ${skill.name}`;
      return installed.has(skill.name) ? `${line}${INSTALLED}` : line;
    })
    .sort()
    .join('\n');
  return {
    text,
    listed: listed.length,
    installed: listed.filter((skill) => installed.has(skill.name)).length,
  };
}

/**
 * The room's skills as told (`text`, what the told record keeps), with how
 * many are listed and how many of those are installed, counted from the
 * skills rather than read back from the lines a description could imitate.
 */
export type RoomSkillsText = { text: string; listed: number; installed: number };

/**
 * What a conversation is told about a room's skills before a message from
 * it, or null when it already has them. `told` is what it was told for this
 * room before, undefined if nothing.
 */
export function roomSkillsNote(
  roomId: string,
  skills: RoomSkillsText,
  told: string | undefined
): string | null {
  const { text, listed, installed } = skills;
  if (told === text) return null;
  if (text === '') {
    if (told === undefined) return null;
    return `[Switch] Room ${roomId} no longer has skills for you. The ones you were told of for it earlier no longer apply.`;
  }
  // On disk, a skill is used as the session's own; only the rest are read.
  const how =
    installed === listed
      ? 'They are installed with your own skills: use one when it fits what you are asked there.'
      : installed > 0
        ? 'Those marked (installed) are among your own skills already; read any other with read_skill (by its name) before replying when it fits, and follow it.'
        : 'When one fits what you are asked there, read it with read_skill (by its name) before replying, and follow it.';
  return (
    (told === undefined
      ? `[Switch] Room ${roomId} has skills for you. ${how}\n`
      : `[Switch] Room ${roomId}'s skills changed. These are the ones you have there now. ${how}\n`) +
    'BEGIN ROOM SKILLS\n' +
    `${text}\n` +
    'END ROOM SKILLS'
  );
}

/**
 * What a conversation is told about a room's instructions before a message
 * from it, or null when it already has them. `told` is what it was told for
 * this room before, undefined if nothing.
 */
export function roomInstructionsNote(
  roomId: string,
  instructions: string,
  told: string | undefined
): string | null {
  if (told === instructions) return null;
  if (instructions.trim() === '') {
    if (told === undefined) return null;
    return `[Switch] Room ${roomId}'s instructions were removed. The ones you were given for it earlier no longer apply.`;
  }
  return (
    (told === undefined
      ? `[Switch] Room ${roomId} has instructions of its own. They apply to everything you do in that room, and override general defaults where they differ:\n`
      : `[Switch] Room ${roomId}'s instructions were changed. From now on, follow these there instead of the ones you were given earlier:\n`) +
    'BEGIN ROOM INSTRUCTIONS\n' +
    `${instructions}\n` +
    'END ROOM INSTRUCTIONS'
  );
}

/**
 * The note for a room whose instructions and skills could not be read: the
 * agent is told so, and how to read them itself, rather than answering as if
 * there were none.
 */
export function roomInstructionsUnreadNote(roomId: string, reason: string): string {
  return (
    `[Switch] Room ${roomId}'s instructions could not be read for you (${reason}). ` +
    `Before you reply, call connect_to_room with room_id ${roomId} and include_general_instructions false, and follow the instructions it returns. ` +
    `Its skills could not be listed for you either: read any of the skills it lists that fits with read_skill.`
  );
}
