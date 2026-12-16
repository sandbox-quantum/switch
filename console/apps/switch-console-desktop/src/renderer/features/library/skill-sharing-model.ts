import { format, formatDistanceStrict } from 'date-fns';
import { isCloudMachine, type ManagedMachine } from '@shared/core/managed-agents/managed-agents';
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
export function skillOwnerSearchText(
  skill: Owned & { canEdit: boolean; kept?: LibrarySkillKept | null }
): string {
  // A kept copy is found by whose skill it was, as its card says "From …".
  if (skill.kept) return skillOwnerName(skill.kept).toLowerCase();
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
  const text = `${keptCause(kept, 'this skill', now)} Your agents keep this version, and nobody can change it. Duplicate it to make your own.`;
  // Shared again, it comes back to the agents that still have this copy.
  if (kept.reason === 'deleted') return text;
  if (kept.ownerInWorkspace && kept.reason === 'unshared') {
    return `${text} If ${skillOwnerName(kept)} shares it again, your agents go back to the live skill.`;
  }
  return `${text} If its owner comes back and shares it again, your agents go back to the live skill.`;
}

/**
 * Why an agent can't take a skill, or null when it can. The server decides in
 * the end (it also counts the agent's built-in skills, which Console can't
 * see); this is so the choice isn't offered when the answer is already known.
 *
 * Old controllers are not blocked: they attach with a warning so the skill
 * starts working as soon as the controller updates.
 */
export function attachBlock(args: {
  skill: Pick<LibrarySkillSummary, 'id' | 'slug'>;
  /** The Library skills already on the agent. */
  attached: readonly Pick<LibrarySkillSummary, 'id' | 'slug'>[];
  maxSkillsPerAgent: number | null;
}): { kind: 'attached' | 'full' | 'name'; text: string } | null {
  const { skill, attached, maxSkillsPerAgent } = args;
  if (attached.some((other) => other.id === skill.id)) {
    return { kind: 'attached', text: 'already attached' };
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

/**
 * Notice on an agent's Skills tab when its controller cannot deliver skills
 * yet. Names the agent's own machine, never a skill owner.
 */
export function outdatedControllerNotice(
  machine: ManagedMachine | null | undefined,
  hasAttached: boolean
): string {
  const lead = hasAttached
    ? "Attached skills aren't reaching this agent yet"
    : "Skills attached here won't reach this agent yet";
  const label = machine?.name ? ` on ${machine.name}` : '';
  if (machine && isCloudMachine(machine)) {
    return `${lead}: your cloud machine is still on an older version. It updates by itself, and they'll reach the agent from its next message once it has. There's nothing you need to do.`;
  }
  if (machine?.kind === 'console') {
    return `${lead}: Switch Console${label} is too old to deliver them. Update Switch Console there, and they'll reach the agent from its next message after that.`;
  }
  return `${lead}: the agent controller${label} is too old to deliver them. Update it, and they'll reach the agent from its next message after that.`;
}

/**
 * Warning under an attachable agent row when its controller is too old to
 * deliver skills yet. Names the viewer's agent's machine.
 */
export function outdatedControllerAttachWarning(
  machine: ManagedMachine | null | undefined
): string {
  if (machine && isCloudMachine(machine)) {
    return 'Your cloud machine is still on an older version. It updates by itself, and the skill starts working once it has. Nothing to do.';
  }
  const place = machine?.name || 'its machine';
  if (machine?.kind === 'console') {
    return `Switch Console on ${place} is too old to deliver skills. It'll be attached now and starts working once Switch Console there is updated.`;
  }
  return `The agent controller on ${place} is too old to deliver skills. It'll be attached now and starts working once it's updated.`;
}

/** One sentence in the post-attach toast for an agent whose machine needs an update. */
export function outdatedControllerToastSentence(
  agentLabel: string,
  machine: ManagedMachine | null | undefined
): string {
  if (machine && isCloudMachine(machine)) {
    return `${agentLabel} gets it once your cloud machine updates by itself.`;
  }
  const place = machine?.name || 'its machine';
  if (machine?.kind === 'console') {
    return `${agentLabel} gets it once Switch Console on ${place} is updated.`;
  }
  return `${agentLabel} gets it once the agent controller on ${place} is updated.`;
}

/** Toast copy after attaching a skill to one or more agents. */
export function attachSuccessToast(
  attached: readonly {
    label: string;
    controllerSupportsSkills?: boolean | null;
    machine?: ManagedMachine | null;
  }[]
): { title: string; description?: string } {
  const title = `Attached to ${listed(attached.map((a) => a.label))}.`;
  const notices = attached
    .filter((a) => a.controllerSupportsSkills === false)
    .map((a) => outdatedControllerToastSentence(a.label, a.machine));
  return notices.length > 0 ? { title, description: notices.join(' ') } : { title };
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

/** Why Share can't be used while the workspace has sharing off. */
export const SHARING_OFF_REASON = 'Your workspace admin has turned off skill sharing.';

/** On the owner's own skill, still marked Shared, while sharing is off. */
export const SHARED_WHILE_OFF_TEXT =
  'Skill sharing is off for this workspace, so nobody else can see or use this skill right now.';

/** Above the skills list and an agent's skills while sharing is off. */
export const SHARING_OFF_LINE =
  'Skill sharing is off for this workspace. Skills shared by other people are hidden and off your agents until an admin turns it back on.';

/** The admin's view of what sharing off hides. */
export const HIDDEN_GROUP_HEADING = 'Hidden while sharing is off';
export const HIDDEN_GROUP_TEXT =
  'Only workspace admins see these. No agent has them and nobody can attach them until sharing is turned back on. You can delete one for everyone.';
export const HIDDEN_PAGE_TEXT =
  'Hidden while skill sharing is off. Only workspace admins can see this page.';

/**
 * Whether a workspace admin is offered "Delete for everyone" on a shared skill.
 * Its owner already has Delete, so they get it only once other people's
 * agents have the skill; anyone else's shared skill always offers it.
 */
export const offersDeleteForEveryone = (
  skill: Pick<LibrarySkillSummary, 'readVisibility' | 'canEdit'> & Reach
) => isShared(skill) && (!skill.canEdit || othersAgents(skill) > 0);

export const DELETE_FOR_EVERYONE_LABEL = 'Delete for everyone…';
export const REMOVED_BY_ADMIN = 'Removed by a workspace admin';

/** The question asked before "Delete for everyone". */
export function removeQuestionText(
  title: string,
  agents: number,
  people: number
): { title: string; body: string } {
  const body =
    agents === 0
      ? "It will be deleted for its owner. No agents have it. This can't be undone."
      : `It will be deleted for its owner and taken off ${agentsText(agents)} belonging to ${peopleText(people)}, including any frozen copies. This can't be undone.`;
  return { title: `Delete "${title}" for everyone?`, body };
}

/** Said once it is done. Its owner may have made it private, or deleted it,
 * just before the removal took hold: then only everyone else's agents lost it. */
export function removedText(
  title: string,
  result: { sourceDeleted: boolean; ownerKept: boolean; ownerName: string | null }
): string {
  if (result.sourceDeleted) return `Deleted "${title}" for everyone.`;
  const owner = result.ownerName ?? 'Its owner';
  if (!result.ownerKept) {
    return `${owner} deleted "${title}" just before. It's been removed from everyone else's agents, including frozen copies.`;
  }
  const still = result.ownerName ?? 'its owner';
  return `${owner} made "${title}" private just before. It's been removed from everyone else's agents, including frozen copies; ${still} still has it as a private skill.`;
}

/** "Scout", "Scout and Triage", "Scout, Triage and Ops". */
function namesText(names: readonly string[]): string {
  if (names.length <= 1) return names[0] ?? '';
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}

/** A notice in the skills list. The owner is told it went; anyone else, which agents it came off. */
export function removalNoticeText(
  notice: {
    skillTitle: string;
    wasOwner: boolean;
    agents: readonly { name: string }[];
    removedAt: string;
  },
  now: Date
): string {
  const on = skillDate(notice.removedAt, now);
  const lead = `"${notice.skillTitle}" was removed by a workspace admin${on ? ` on ${on}` : ''}.`;
  if (notice.wasOwner || notice.agents.length === 0) return lead;
  return `${lead} It was on ${namesText(notice.agents.map((agent) => agent.name))}.`;
}

/** On the page of a skill that was removed. */
export function removedPageText(removedAt: string, now: Date): string {
  const on = skillDate(removedAt, now);
  return `This skill was removed from the workspace${on ? ` on ${on}` : ''}.`;
}
