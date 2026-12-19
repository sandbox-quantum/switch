import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SkillKept } from "@switch-console/switch-client/contracts/skills";
import { ApiError } from "../../data/gatewayCall";
import {
  attachBlock,
  attachSuccessNotice,
  duplicatedText,
  isSkillGone,
  keptPageText,
  keptRowText,
  outdatedControllerAttachWarning,
  removalNoticeText,
  removeQuestionText,
  removedText,
  ownerAndUpdated,
  othersText,
  readerDeliveryWarning,
  skillRowText,
  stoppedSharingText,
  yourAgentsText,
} from "./skillSharing";

function kept(over: Partial<SkillKept> = {}): SkillKept {
  return {
    owner_name: "Ada Lovelace",
    owner_in_workspace: true,
    kept_at: "2026-12-11T09:00:00Z",
    reason: "unshared",
    ...over,
  };
}

const shared = {
  can_edit: true,
  read_visibility: "public" as const,
  attached_agents_count: 2,
  others_agents_count: 5,
  others_people_count: 3,
  owner_name: "Ada Lovelace",
  updated_at: "2026-12-14T10:00:00Z",
};

describe("skill sharing words", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-14T12:00:00Z"));
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("counts other people's agents for the owner, and never names a former member", () => {
    expect(othersText({ others_agents_count: 1, others_people_count: 1 })).toBe("1 agent of 1 other person");
    expect(othersText(shared, { other: false })).toBe("5 agents of 3 people");
    expect(yourAgentsText(shared)).toBe("2 · +5 others'");
    // Private again, or someone else's: only the viewer's own count.
    expect(yourAgentsText({ ...shared, read_visibility: "private" })).toBe("2");
    expect(yourAgentsText({ ...shared, can_edit: false, others_agents_count: null })).toBe("2");
    expect(ownerAndUpdated(shared)).toBe("Ada Lovelace · updated 2 hr ago");
    expect(ownerAndUpdated({ ...shared, owner_in_workspace: false })).toMatch(/^a former member · /);
  });

  it("says whose a skill is on a narrow row", () => {
    expect(skillRowText(shared)).toBe("You · in 2 of your agents, 5 of others'");
    expect(skillRowText({ ...shared, can_edit: false, others_agents_count: null })).toBe(
      "Ada Lovelace · updated 2 hr ago · in 2 of your agents",
    );
  });

  it("says why a kept copy stopped getting updates", () => {
    expect(keptRowText(kept(), "2026-12-09T08:00:00Z")).toBe(
      "Ada Lovelace stopped sharing it on 2026-12-11. This agent keeps the version from 2026-12-09.",
    );
    expect(keptPageText(kept({ reason: "owner_left", owner_in_workspace: false }))).toBe(
      "Its owner left the workspace on 2026-12-11. Your agents keep this version, and nobody can change it. Duplicate it to make your own. If its owner comes back and shares it again, your agents go back to the live skill.",
    );
    expect(keptPageText(kept({ reason: "deleted" }))).toMatch(/^Its owner deleted this skill on .* Duplicate it to make your own\.$/);
    // Shared again, it comes back on its own, and the page says so.
    expect(keptPageText(kept())).toMatch(
      / Duplicate it to make your own\. If Ada Lovelace shares it again, your agents go back to the live skill\.$/,
    );
    expect(keptPageText(kept({ owner_in_workspace: false }))).toMatch(/^A former member stopped sharing this skill/);
    // Nobody can fix a kept copy that can't be delivered, so it doesn't point at an owner.
    expect(readerDeliveryWarning({ kept: kept() })).toBe(
      "This copy can't reach agents, and nobody can change it. Duplicate it to fix your own.",
    );
  });

  it("says what a copy gives up, unless it was a kept copy already", () => {
    const copy = { title: "Triage" };
    expect(duplicatedText(copy, { owner_name: "Ada Lovelace" })).toBe(
      "Duplicated to your Library. \"Triage\" is now yours and private. It won't get Ada Lovelace's updates. Tool permissions and hooks from its header aren't copied: edit it to add them.",
    );
    expect(duplicatedText(copy, { owner_name: "Ada Lovelace", kept: kept() })).toBe(
      "Duplicated to your Library. \"Triage\" is now yours and private. Tool permissions and hooks from its header aren't copied: edit it to add them.",
    );
  });

  it("says why an agent cannot take a skill, allowing old controllers with a warning", () => {
    const skill = { id: "s1", slug: "release-notes" };
    const base = { skill, attached: [], maxSkillsPerAgent: 2 };
    expect(attachBlock(base)).toBeNull();
    expect(attachBlock({ ...base, attached: [skill] })?.kind).toBe("attached");
    expect(attachBlock({ ...base, attached: [{ id: "s2", slug: "release-notes" }] })?.text).toBe(
      "already has a skill called release-notes",
    );
    expect(
      attachBlock({
        ...base,
        attached: [
          { id: "s2", slug: "a" },
          { id: "s3", slug: "b" },
        ],
      })?.text,
    ).toBe("has 2 skills, the most it can have");

    expect(outdatedControllerAttachWarning({ controller_kind: "console", controller_name: "Studio Mac" })).toBe(
      "Switch Console on Studio Mac is too old to deliver skills. It'll be attached now and starts working once Switch Console there is updated.",
    );
    expect(outdatedControllerAttachWarning({ controller_kind: "ec2", controller_name: "Cloud" })).toBe(
      "Your Switch Cloud device is still on an older version. It updates by itself, and the skill starts working once it has. Nothing to do.",
    );
    expect(outdatedControllerAttachWarning({ controller_kind: "agent_controller", controller_name: "Build Box" })).toBe(
      "The agent controller on Build Box is too old to deliver skills. It'll be attached now and starts working once it's updated.",
    );
    expect(outdatedControllerAttachWarning({})).toContain("on its device");
    expect(
      attachSuccessNotice([
        {
          label: "Ops helper",
          controller_supports_skills: false,
          controller_kind: "console",
          controller_name: "Studio Mac",
        },
      ]),
    ).toBe("Attached to Ops helper. Ops helper gets it once Switch Console on Studio Mac is updated.");
  });

  it("doesn't take a missing agent for a skill that stopped being shared", () => {
    expect(isSkillGone(new ApiError(404, "Skill not found", "Skill not found"))).toBe(true);
    expect(isSkillGone(new ApiError(404, "Agent not found", "Agent not found"))).toBe(false);
  });

  it("names the agents that got a skill before it stopped being shared", () => {
    expect(stoppedSharingText(["Scout"])).toBe(
      "Attached to Scout before the skill stopped being shared. It keeps a copy, which won't get updates.",
    );
    expect(stoppedSharingText(["Scout", "Triage", "Ops"])).toMatch(
      /^Attached to Scout, Triage and Ops before .* They keep a copy/,
    );
  });

  it("words removing a skill from the workspace, with one agent and with many", () => {
    expect(removeQuestionText("Triage", 1, 1).body).toBe(
      "It will be deleted for its owner and taken off 1 agent belonging to 1 person, including any frozen copies. This can't be undone.",
    );
    expect(removeQuestionText("Triage", 5, 3)).toEqual({
      title: 'Delete "Triage" for everyone?',
      body: "It will be deleted for its owner and taken off 5 agents belonging to 3 people, including any frozen copies. This can't be undone.",
    });
    expect(removeQuestionText("Triage", 0, 0).body).toBe(
      "It will be deleted for its owner. No agents have it. This can't be undone.",
    );
  });

  it("tells the owner a skill was removed, and anyone else which agents it came off", () => {
    const notice = { skill_title: "Triage", removed_at: "2026-12-14T10:00:00+00:00" };
    expect(removalNoticeText({ ...notice, was_owner: true, agents: [] })).toMatch(
      /^"Triage" was removed by a workspace admin on .+\.$/,
    );
    expect(
      removalNoticeText({ ...notice, was_owner: false, agents: [{ name: "Scout" }, { name: "Ops" }] }),
    ).toMatch(/\. It was on Scout and Ops\.$/);
  });

  it("tells the admin when the owner made it private just before the removal", () => {
    expect(removedText("Triage", { source_deleted: true, owner_name: "Ada" })).toBe(
      'Deleted "Triage" for everyone.',
    );
    expect(removedText("Triage", { source_deleted: false, owner_kept: true, owner_name: "Ada" })).toBe(
      'Ada made "Triage" private just before. It\'s been removed from everyone else\'s agents, including frozen copies; Ada still has it as a private skill.',
    );
  });

  it("never says the owner still has a skill they deleted", () => {
    expect(removedText("Triage", { source_deleted: false, owner_kept: false, owner_name: "Ada" })).toBe(
      'Ada deleted "Triage" just before. It\'s been removed from everyone else\'s agents, including frozen copies.',
    );
    expect(removedText("Triage", { source_deleted: false, owner_kept: false, owner_name: null })).toMatch(
      /^Its owner deleted "Triage" just before\./,
    );
  });
});
