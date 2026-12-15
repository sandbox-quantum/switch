import { ApiError, type SkillKept, type SkillSummary } from "../../data/api";
import { formatDate, formatRelative } from "../../theme/format";

/**
 * The words for a skill that is, or was, shared with the workspace: whose it
 * is, when it changed, how many agents have it, and why a copy stopped getting
 * updates. Kept apart from the screens so the wording has one place and a test.
 */

export const SKILLS_PATH = "/resources?tab=skills";
export const skillPath = (id: string) => `/resources/skills/${id}`;

/** What a skill's page is told by the page that opened it. */
export interface SkillPageState {
  /** Said once in a toast, such as after a skill was duplicated. */
  notice?: string;
  /** The agent whose Skills section a kept copy was opened from, to lead back to. */
  fromAgent?: { name: string; path: string };
}

/**
 * The skill is no longer there for this viewer: deleted, or no longer shared.
 * Attaching can also fail for an agent that is gone, which is not this.
 */
export const isSkillGone = (err: unknown) =>
  err instanceof ApiError && err.status === 404 && err.detail !== "Agent not found";

export const SKILL_GONE_TEXT = "This skill isn't available. Its owner may have stopped sharing it.";

type Owned = { owner_name?: string | null; owner_in_workspace?: boolean };

/** Who a skill belongs to. Someone who left the workspace is not named. */
export function skillOwnerName(owner: Owned): string {
  return owner.owner_in_workspace !== false && owner.owner_name ? owner.owner_name : "a former member";
}

export const isShared = (skill: Pick<SkillSummary, "read_visibility">) => skill.read_visibility === "public";

/** Whether the skill is the viewer's to change. Someone else's shared skill
 * and a kept copy are not. */
export const canEdit = (skill: Pick<SkillSummary, "can_edit">) => skill.can_edit !== false;

const capitalised = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

export const agentsText = (count: number) => (count === 1 ? "1 agent" : `${count} agents`);
export const peopleText = (count: number) => (count === 1 ? "1 person" : `${count} people`);

type Reach = Pick<SkillSummary, "others_agents_count" | "others_people_count">;

/** Other people's agents that have the skill. Zero for anyone but its owner, who alone is told. */
export const othersAgents = (skill: Reach) => skill.others_agents_count ?? 0;

/** "3 agents of 2 other people": counts only, since their agents are not the owner's to see. */
export function othersText(skill: Reach, { other = true }: { other?: boolean } = {}): string {
  const people = skill.others_people_count ?? 0;
  const who = other ? (people === 1 ? "1 other person" : `${people} other people`) : peopleText(people);
  return `${agentsText(othersAgents(skill))} of ${who}`;
}

/** "2 hr ago" within a week, then the date, as it reads after "updated". */
export function skillWhen(iso: string): string {
  if (Number.isNaN(new Date(iso).getTime())) return "";
  const when = formatRelative(iso);
  return when === "Just now" ? "just now" : when;
}

/** The date alone, or null when there is none to give. */
function skillDate(iso: string | null): string | null {
  return iso && !Number.isNaN(new Date(iso).getTime()) ? formatDate(iso) : null;
}

/** "Ada Lovelace · updated 2 hr ago", after "Owned by" or "By". */
export function ownerAndUpdated(skill: Owned & { updated_at: string }): string {
  const when = skillWhen(skill.updated_at);
  return when ? `${skillOwnerName(skill)} · updated ${when}` : skillOwnerName(skill);
}

type Counted = Pick<SkillSummary, "can_edit" | "read_visibility" | "attached_agents_count"> & Reach;

/** The "Your agents" cell: the viewer's own, and for a skill they share, other people's too. */
export function yourAgentsText(skill: Counted): string {
  const mine = String(skill.attached_agents_count);
  return canEdit(skill) && isShared(skill) && othersAgents(skill) > 0
    ? `${mine} · +${othersAgents(skill)} others'`
    : mine;
}

/** The second line of a skill's row on a narrow screen. */
export function skillRowText(skill: Counted & Owned & { updated_at: string }): string {
  const mine = skill.attached_agents_count;
  if (!canEdit(skill)) {
    const when = skillWhen(skill.updated_at);
    return [skillOwnerName(skill), when && `updated ${when}`, `in ${mine} of your agents`]
      .filter(Boolean)
      .join(" · ");
  }
  const others = isShared(skill) && othersAgents(skill) > 0 ? `, ${othersAgents(skill)} of others'` : "";
  return `You · in ${mine} of your agents${others}`;
}

/** What ended the sharing, as the start of a sentence: who did what, and when. */
function keptCause(kept: SkillKept, object: "it" | "this skill"): string {
  const on = skillDate(kept.kept_at);
  const when = on ? ` on ${on}` : "";
  if (kept.reason === "deleted") return `Its owner deleted ${object}${when}.`;
  if (kept.reason === "owner_left") return `Its owner left the workspace${when}.`;
  return `${capitalised(skillOwnerName(kept))} stopped sharing ${object}${when}.`;
}

/** Under a kept copy's row on an agent: why it stopped, and which version stays. */
export function keptRowText(kept: SkillKept, updatedAt: string): string {
  const version = skillDate(updatedAt);
  const keeps = version ? `This agent keeps the version from ${version}.` : "This agent keeps it.";
  return `${keptCause(kept, "it")} ${keeps}`;
}

/** On a kept copy's page, after "No longer updated." */
export function keptPageText(kept: SkillKept): string {
  return `${keptCause(kept, "this skill")} Your agents keep this version, and nobody can change it. Duplicate it to make your own.`;
}

/** Under a kept copy's title: whose it was, and which version this is. */
/**
 * Why a skill the viewer can't change isn't reaching agents. The server's own
 * sentence tells the owner how to fix it, which a reader can't do.
 */
export const readerDeliveryWarning = (skill: { kept?: SkillKept | null }) =>
  skill.kept
    ? "This copy can't reach agents, and nobody can change it. Duplicate it to fix your own."
    : "This skill can't reach agents right now. Its owner needs to fix it.";

export function keptVersionText(kept: SkillKept, updatedAt: string): string {
  const version = skillDate(updatedAt);
  return version ? `Owned by ${skillOwnerName(kept)} · version from ${version}` : `Owned by ${skillOwnerName(kept)}`;
}

/** What the toast says once a skill has been copied into the viewer's Library. */
export function duplicatedText(
  copy: Pick<SkillSummary, "title">,
  from: Pick<SkillSummary, "kept"> & Owned,
): string {
  // A kept copy gets no updates anyway, so there is nothing more to give up.
  const updates = from.kept ? "" : ` It won't get ${skillOwnerName(from)}'s updates.`;
  return `Duplicated to your Library. "${copy.title}" is now yours and private.${updates}`;
}

/**
 * Why an agent can't take a skill, or null when it can. The server decides in
 * the end (it also counts the agent's built-in skills, which the dashboard
 * can't see); this is so the choice isn't offered when the answer is known.
 */
export function attachBlock(args: {
  skill: Pick<SkillSummary, "id" | "slug">;
  controllerSupportsSkills: boolean | null | undefined;
  /** The Library skills already on the agent. */
  attached: readonly Pick<SkillSummary, "id" | "slug">[];
  maxSkillsPerAgent: number | null;
}): { kind: "attached" | "device" | "full" | "name"; text: string } | null {
  const { skill, attached, maxSkillsPerAgent } = args;
  if (attached.some((other) => other.id === skill.id)) {
    return { kind: "attached", text: "already attached" };
  }
  if (args.controllerSupportsSkills === false) {
    return { kind: "device", text: "its device needs an update" };
  }
  if (attached.some((other) => other.slug === skill.slug)) {
    return { kind: "name", text: `already has a skill called ${skill.slug}` };
  }
  if (maxSkillsPerAgent !== null && attached.length >= maxSkillsPerAgent) {
    return {
      kind: "full",
      text: `has ${attached.length === 1 ? "1 skill" : `${attached.length} skills`}, the most it can have`,
    };
  }
  return null;
}

/** "Scout", "Scout and Triage", "Scout, Triage and Ops". */
function listed(names: readonly string[]): string {
  if (names.length <= 1) return names[0] ?? "";
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/**
 * Said when a skill stops being shared partway through attaching it to several
 * agents: the ones that got it are named, since they now hold a kept copy.
 */
export function stoppedSharingText(names: readonly string[]): string {
  const keep = names.length === 1 ? "It keeps a copy" : "They keep a copy";
  return `Attached to ${listed(names)} before the skill stopped being shared. ${keep}, which won't get updates.`;
}
