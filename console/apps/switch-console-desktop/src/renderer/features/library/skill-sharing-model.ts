import { format, formatDistanceStrict } from 'date-fns';
import type { LibrarySkillKept, LibrarySkillSummary } from '@shared/core/switch-servers/skills';

/**
 * The words for a skill that is, or was, shared with the workspace: whose it
 * is, when it changed, how many agents have it, and why a copy stopped getting
 * updates. Kept apart from the screens so the wording has one place and a test.
 */

const WEEK_MS = 7 * 24 * 60 * 60 * 1000;

/** "11 Dec", with the year once it isn't this one. */
export function skillDate(iso: string | null, now: Date): string | null {
  if (!iso) return null;
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return null;
  return format(at, at.getFullYear() === now.getFullYear() ? 'd MMM' : 'd MMM yyyy');
}

/** "2 hours ago" within a week, then the date. */
export function skillWhen(iso: string, now: Date): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return '';
  const elapsed = now.getTime() - at.getTime();
  if (elapsed < 60_000) return 'just now';
  if (elapsed < WEEK_MS) return `${formatDistanceStrict(at, now)} ago`;
  return skillDate(iso, now) ?? '';
}

/** The full date and time, for the tooltip on a shortened one. */
export function skillTimestamp(iso: string | null): string | undefined {
  if (!iso) return undefined;
  const at = new Date(iso);
  return Number.isNaN(at.getTime()) ? undefined : format(at, 'd MMM yyyy, HH:mm');
}

type Owned = { ownerName: string | null; ownerInWorkspace: boolean };

/** Who a skill belongs to. Someone who left the workspace is not named. */
export function skillOwnerName(owner: Owned): string {
  return owner.ownerInWorkspace && owner.ownerName ? owner.ownerName : 'a former member';
}

/**
 * Why a skill the viewer can't change isn't reaching agents. The server's own
 * sentence tells the owner how to fix it, which a reader can't do.
 */
export const readerDeliveryWarning = (skill: { kept?: LibrarySkillKept | null }) =>
  skill.kept
    ? "This copy can't reach agents, and nobody can change it. Duplicate it to fix your own."
    : "This skill can't reach agents right now. Its owner needs to fix it.";

/**
 * What a search of the list reads for whose a skill is: "you" for your own, as
 * its card says, and otherwise only the name the card shows.
 */
export function skillOwnerSearchText(skill: Owned & { canEdit: boolean }): string {
  return (skill.canEdit ? 'you' : skillOwnerName(skill)).toLowerCase();
}

const capitalised = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

export const agentsText = (count: number) => (count === 1 ? '1 agent' : `${count} agents`);
export const peopleText = (count: number) => (count === 1 ? '1 person' : `${count} people`);

type Reach = Pick<LibrarySkillSummary, 'othersAgentsCount' | 'othersPeopleCount'>;

/** Other people's agents that have the skill. Zero for anyone but its owner, who alone is told. */
export const othersAgents = (skill: Reach) => skill.othersAgentsCount ?? 0;

/** "3 agents of 2 other people": counts only, since their agents are not the owner's to see. */
export function othersText(skill: Reach, { other = true }: { other?: boolean } = {}): string {
  const people = skill.othersPeopleCount ?? 0;
  const who = other
    ? people === 1
      ? '1 other person'
      : `${people} other people`
    : peopleText(people);
  return `${agentsText(othersAgents(skill))} of ${who}`;
}

export const isShared = (skill: Pick<LibrarySkillSummary, 'readVisibility'>) =>
  skill.readVisibility === 'public';

/** How many agents have the skill, for the last line of its card. */
export function cardAgentsText(
  skill: Pick<LibrarySkillSummary, 'canEdit' | 'readVisibility' | 'attachedAgentsCount'> & Reach
): string {
  const mine = skill.attachedAgentsCount;
  if (!skill.canEdit) return mine === 0 ? 'Not in your agents' : `In ${mine} of your agents`;
  if (!isShared(skill)) {
    return mine === 0 ? 'In no agents' : mine === 1 ? 'In 1 agent' : `In ${mine} agents`;
  }
  const own = mine === 0 ? 'In none of your agents' : `In ${mine} of your agents`;
  return othersAgents(skill) > 0 ? `${own} · ${othersText(skill)}` : own;
}

/** "Ada Lovelace · updated 2 hours ago", after "Owned by" or "By". */
export function ownerAndUpdated(skill: Owned & { updatedAt: string }, now: Date): string {
  const when = skillWhen(skill.updatedAt, now);
  return when ? `${skillOwnerName(skill)} · updated ${when}` : skillOwnerName(skill);
}

/** What ended the sharing, as the start of a sentence: who did what, and when. */
function keptCause(kept: LibrarySkillKept, object: 'it' | 'this skill', now: Date): string {
  const on = skillDate(kept.keptAt, now);
  const when = on ? ` on ${on}` : '';
  if (kept.reason === 'deleted') return `Its owner deleted ${object}${when}.`;
  if (kept.reason === 'owner_left') return `Its owner left the workspace${when}.`;
  return `${capitalised(skillOwnerName(kept))} stopped sharing ${object}${when}.`;
}

/** Under a kept copy's row on an agent: why it stopped, and which version stays. */
export function keptRowText(kept: LibrarySkillKept, updatedAt: string, now: Date): string {
  const version = skillDate(updatedAt, now);
  const keeps = version ? `This agent keeps the version from ${version}.` : 'This agent keeps it.';
  return `${keptCause(kept, 'it', now)} ${keeps}`;
}

/** On a kept copy's page, after "No longer updated." */
export function keptPageText(kept: LibrarySkillKept, now: Date): string {
  return `${keptCause(kept, 'this skill', now)} Your agents keep this version, and nobody can change it. Duplicate it to make your own.`;
}

/**
 * Why an agent can't take a skill, or null when it can. The server decides in
 * the end (it also counts the agent's built-in skills, which Console can't
 * see); this is so the choice isn't offered when the answer is already known.
 */
export function attachBlock(args: {
  skill: Pick<LibrarySkillSummary, 'id' | 'slug'>;
  controllerSupportsSkills: boolean | null | undefined;
  /** The Library skills already on the agent. */
  attached: readonly Pick<LibrarySkillSummary, 'id' | 'slug'>[];
  maxSkillsPerAgent: number | null;
}): { kind: 'attached' | 'machine' | 'full' | 'name'; text: string } | null {
  const { skill, attached, maxSkillsPerAgent } = args;
  if (attached.some((other) => other.id === skill.id)) {
    return { kind: 'attached', text: 'already attached' };
  }
  if (args.controllerSupportsSkills === false) {
    return { kind: 'machine', text: 'its machine needs an update' };
  }
  if (attached.some((other) => other.slug === skill.slug)) {
    return { kind: 'name', text: `already has a skill called ${skill.slug}` };
  }
  if (maxSkillsPerAgent !== null && attached.length >= maxSkillsPerAgent) {
    return {
      kind: 'full',
      text: `has ${attached.length === 1 ? '1 skill' : `${attached.length} skills`}, the most it can have`,
    };
  }
  return null;
}

/** "Scout", "Scout and Triage", "Scout, Triage and Ops". */
function listed(names: readonly string[]): string {
  if (names.length <= 1) return names[0] ?? '';
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}

/**
 * Said when a skill stops being shared partway through attaching it to several
 * agents: the ones that got it are named, since they now hold a kept copy.
 */
export function stoppedSharingText(names: readonly string[]): string {
  const keep = names.length === 1 ? 'It keeps a copy' : 'They keep a copy';
  return `Attached to ${listed(names)} before the skill stopped being shared. ${keep}, which won't get updates.`;
}
