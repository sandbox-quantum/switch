/**
 * What an agent's Skills list says when a skill didn't reach the agent's
 * machine, from the `status`, `device_code` and `device_note` the server gives
 * each skill there. Console says "machine" where the web dashboard says
 * "device". A value this doesn't know (an older or newer server) says nothing.
 */

export type MachineWord = 'machine' | 'device';

/**
 * Each room an agent has settings of its own in carries a full copy of its
 * setup (instructions and Switch's context), so the room count, not the room
 * instructions, is what makes that part large.
 */
const ROOMS_ARE_LARGEST =
  "Its settings for particular rooms are the largest part, since each of those rooms carries a full copy of its setup: clear them in rooms that don't need them, or take it out of rooms it doesn't need.";

/** The line under one skill, or null when there's nothing to say. */
export function skillDeliveryLine(
  skill: { status?: string | null; device_code?: string | null },
  word: MachineWord
): string | null {
  switch (skill.status) {
    case 'over_count':
      return 'Not sent: this agent has more skills than it can take. Detach one to make room.';
    case 'device_previous_version':
      return `This ${word} is still using the previous version of this skill. Switch is retrying.`;
    case 'device_needs_update':
      return skill.device_code === 'host_outdated'
        ? `Not loaded yet: this ${word} loads this skill when the agent restarts.`
        : `Not loaded: this ${word} needs an update to load this skill.`;
    case 'device_problem':
      switch (skill.device_code) {
        case 'fetch_failed':
          return `Not loaded yet: this ${word} couldn't download this skill. Switch will try again.`;
        case 'write_failed':
          return `Not loaded yet: this ${word} couldn't save this skill. Switch will try again.`;
        case 'unreadable':
          return `Not loaded: this ${word} couldn't read this skill. Restarting the agent fetches it again.`;
        case 'too_large':
          return `Not loaded: this skill is larger than this ${word} can take. Update Switch on this ${word}.`;
        default:
          return `Not loaded on this ${word}.`;
      }
    default:
      return null;
  }
}

/** The line about the agent's skills as a whole (the managed agent's
 * `skills_note`), or null. */
export function skillDeliveryNote(
  note: string | null | undefined,
  word: MachineWord
): string | null {
  switch (note) {
    case 'config_too_large':
      return `This agent's settings are too large for this ${word} to load, so its newest changes haven't reached it.`;
    case 'config_too_large_instructions':
      return `This agent's settings are too large for this ${word} to load, so its newest changes haven't reached it. Its instructions are the largest part: shorten them.`;
    case 'config_too_large_rooms':
      return `This agent's settings are too large for this ${word} to load, so its newest changes haven't reached it. ${ROOMS_ARE_LARGEST}`;
    case 'config_too_large_skills':
      return `This agent's settings are too large for this ${word} to load, so its newest changes haven't reached it. Its skills are the largest part: detach one, or update Switch on this ${word}.`;
    case 'skills_retrying':
      return `This ${word} couldn't save the agent's skills. It keeps the ones it had, and Switch will try again.`;
    case 'skills_check_failed':
      return `This ${word} couldn't check this agent's skills, so it keeps its current setup and tries again.`;
    case 'skills_unreadable':
      return `This ${word} couldn't read the list of this agent's skills, so it runs without them. Restarting the agent fetches them again.`;
    case 'built_in_not_loaded':
      return `Some of this agent's built-in skills didn't reach this ${word} yet. Switch will try again.`;
    case 'built_in_needs_update':
      return `Some of this agent's built-in skills need an update to Switch on this ${word} to load.`;
    case 'built_in_previous_version':
      return `This ${word} is still using the previous version of some of this agent's built-in skills. Switch is retrying.`;
    case 'built_in_after_restart':
      return `Some of this agent's built-in skills load on this ${word} when the agent restarts.`;
    case 'controller_outdated':
      return `This ${word} needs an update to load all of this agent's skills.`;
    default:
      return null;
  }
}
