import type { SkillKept, SkillSummary } from "@switch-console/switch-client/contracts/skills";
import { ApiError } from "../../data/gatewayCall";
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
export function skillRowText(
  skill: Counted & Owned & { updated_at: string; kept?: SkillKept | null },
): string {
  const mine = skill.attached_agents_count;
  if (skill.kept) {
    const version = skillDate(skill.updated_at);
    return [skillOwnerName(skill.kept), version && `version from ${version}`, `in ${mine} of your agents`]
      .filter(Boolean)
      .join(" · ");
  }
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
  const text = `${keptCause(kept, "this skill")} Your agents keep this version, and nobody can change it. Duplicate it to make your own.`;
  // Shared again, it comes back to the agents that still have this copy.
  if (kept.reason === "deleted") return text;
  if (kept.owner_in_workspace && kept.reason === "unshared") {
    return `${text} If ${skillOwnerName(kept)} shares it again, your agents go back to the live skill.`;
  }
  return `${text} If its owner comes back and shares it again, your agents go back to the live skill.`;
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
  // Someone else's skill comes over without those header keys (the server leaves them out).
  return `Duplicated to your Library. "${copy.title}" is now yours and private.${updates} Tool permissions and hooks from its header aren't copied: edit it to add them.`;
}

/**
 * Why an agent can't take a skill, or null when it can. The server decides in
 * the end (it also counts the agent's built-in skills, which the dashboard
 * can't see); this is so the choice isn't offered when the answer is known.
 *
 * Old controllers are not blocked: they attach with a warning so the skill
 * starts working as soon as the controller updates.
 */
export function attachBlock(args: {
  skill: Pick<SkillSummary, "id" | "slug">;
  /** The Library skills already on the agent. */
  attached: readonly Pick<SkillSummary, "id" | "slug">[];
  maxSkillsPerAgent: number | null;
}): { kind: "attached" | "full" | "name"; text: string } | null {
  const { skill, attached, maxSkillsPerAgent } = args;
  if (attached.some((other) => other.id === skill.id)) {
    return { kind: "attached", text: "already attached" };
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

export interface ControllerDeviceInfo {
  controller_kind?: string | null;
  controller_name?: string | null;
}

/**
 * Notice on an agent's Skills section when its controller cannot deliver skills
 * yet. Names the agent's own device, never a skill owner.
 */
export function outdatedControllerNotice(info: ControllerDeviceInfo, hasAttached: boolean): string {
  const lead = hasAttached
    ? "Attached skills aren't reaching this agent yet"
    : "Skills attached here won't reach this agent yet";
  const place = info.controller_name ? ` on ${info.controller_name}` : "";
  if (info.controller_kind === "console") {
    return `${lead}: Switch Console${place} is too old to deliver them. Update Switch Console there, and they'll reach the agent from its next message after that.`;
  }
  if (info.controller_kind === "ec2") {
    return `${lead}: your Switch Cloud device is still on an older version. It updates by itself, and they'll reach the agent from its next message once it has. There's nothing you need to do.`;
  }
  return `${lead}: the agent controller${place} is too old to deliver them. Update it, and they'll reach the agent from its next message after that.`;
}

/**
 * Warning under an attachable agent row when its controller is too old to
 * deliver skills yet. Names the viewer's agent's device.
 */
export function outdatedControllerAttachWarning(info: ControllerDeviceInfo): string {
  if (info.controller_kind === "ec2") {
    return "Your Switch Cloud device is still on an older version. It updates by itself, and the skill starts working once it has. Nothing to do.";
  }
  const place = info.controller_name || "its device";
  if (info.controller_kind === "console") {
    return `Switch Console on ${place} is too old to deliver skills. It'll be attached now and starts working once Switch Console there is updated.`;
  }
  return `The agent controller on ${place} is too old to deliver skills. It'll be attached now and starts working once it's updated.`;
}

/** One sentence in the post-attach toast for an agent whose device needs an update. */
export function outdatedControllerToastSentence(agentLabel: string, info: ControllerDeviceInfo): string {
  if (info.controller_kind === "ec2") {
    return `${agentLabel} gets it once your Switch Cloud device updates by itself.`;
  }
  const place = info.controller_name || "its device";
  if (info.controller_kind === "console") {
    return `${agentLabel} gets it once Switch Console on ${place} is updated.`;
  }
  return `${agentLabel} gets it once the agent controller on ${place} is updated.`;
}

/** Snackbar copy after attaching a skill to one or more agents. */
export function attachSuccessNotice(
  attached: readonly (ControllerDeviceInfo & {
    label: string;
    controller_supports_skills?: boolean | null;
  })[],
): string {
  const lead = `Attached to ${listed(attached.map((a) => a.label))}.`;
  const notices = attached
    .filter((a) => a.controller_supports_skills === false)
    .map((a) => outdatedControllerToastSentence(a.label, a));
  return notices.length > 0 ? `${lead} ${notices.join(" ")}` : lead;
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

/** Why Share can't be used while the workspace has sharing off. */
export const SHARING_OFF_REASON = "Your workspace admin has turned off skill sharing.";

/** On the owner's own skill, still marked Shared, while sharing is off. */
export const SHARED_WHILE_OFF_TEXT =
  "Skill sharing is off for this workspace, so nobody else can see or use this skill right now.";

/** Above the skills list and an agent's skills while sharing is off. */
export const SHARING_OFF_LINE =
  "Skill sharing is off for this workspace. Skills shared by other people are hidden and off your agents until an admin turns it back on.";

/** The admin's view of what sharing off hides. */
export const HIDDEN_GROUP_HEADING = "Hidden while sharing is off";
export const HIDDEN_GROUP_TEXT =
  "Only workspace admins see these. No agent has them and nobody can attach them until sharing is turned back on. You can delete one for everyone.";
export const HIDDEN_PAGE_TEXT = "Hidden while skill sharing is off. Only workspace admins can see this page.";

/**
 * Whether a workspace admin is offered "Delete for everyone" on a shared skill.
 * Its owner already has Delete, so they get it only once other people's
 * agents have the skill; anyone else's shared skill always offers it.
 */
export const offersDeleteForEveryone = (skill: Pick<SkillSummary, "read_visibility" | "can_edit" | "others_agents_count">) =>
  isShared(skill) && (!skill.can_edit || othersAgents(skill) > 0);

export const DELETE_FOR_EVERYONE_LABEL = "Delete for everyone…";
export const REMOVED_BY_ADMIN = "Removed by a workspace admin";

/** The workspace setting, in workspace settings › General. */
export const SHARING_SETTING_HELP =
  "When this is off, nobody can share a skill, and skills shared by other people are hidden and taken off agents. Nothing is deleted: turning it back on restores them.";

/** Asked before turning sharing off, when it affects any agent. */
export function turnOffQuestionText(agents: number): { title: string; body: string } {
  return {
    title: "Turn off skill sharing?",
    body: `Skills shared by other people will come off ${agentsText(agents)} until you turn this back on. People keep their own skills.`,
  };
}

/** The question asked before "Delete for everyone". */
export function removeQuestionText(title: string, agents: number, people: number): { title: string; body: string } {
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
  result: { source_deleted: boolean; owner_kept?: boolean; owner_name?: string | null },
): string {
  if (result.source_deleted) return `Deleted "${title}" for everyone.`;
  const owner = result.owner_name ?? "Its owner";
  if (!result.owner_kept) {
    return `${owner} deleted "${title}" just before. It's been removed from everyone else's agents, including frozen copies.`;
  }
  const still = result.owner_name ?? "its owner";
  return `${owner} made "${title}" private just before. It's been removed from everyone else's agents, including frozen copies; ${still} still has it as a private skill.`;
}

/** A notice in the skills list. The owner is told it went; anyone else, which agents it came off. */
export function removalNoticeText(notice: {
  skill_title: string;
  was_owner: boolean;
  agents: readonly { name: string }[];
  removed_at: string;
}): string {
  const on = skillDate(notice.removed_at);
  const lead = `"${notice.skill_title}" was removed by a workspace admin${on ? ` on ${on}` : ""}.`;
  if (notice.was_owner || notice.agents.length === 0) return lead;
  return `${lead} It was on ${listed(notice.agents.map((agent) => agent.name))}.`;
}

/** On the page of a skill that was removed. */
export function removedPageText(removedAt: string): string {
  const on = skillDate(removedAt);
  return `This skill was removed from the workspace${on ? ` on ${on}` : ""}.`;
}

/** The date a notice shows on an agent's row. */
export const removedOn = (removedAt: string): string | null => skillDate(removedAt);
