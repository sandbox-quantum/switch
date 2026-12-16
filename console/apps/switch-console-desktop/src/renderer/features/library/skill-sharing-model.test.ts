import { describe, expect, it } from 'vitest';
import type { LibrarySkillKept } from '@shared/core/switch-servers/skills';
import {
  attachBlock,
  attachSuccessToast,
  cardAgentsText,
  keptPageText,
  keptRowText,
  othersText,
  outdatedControllerAttachWarning,
  removalNoticeText,
  removeQuestionText,
  removedText,
  skillOwnerName,
  skillOwnerSearchText,
  skillWhen,
  stoppedSharingText,
} from './skill-sharing-model';

const NOW = new Date('2026-12-14T12:00:00Z');

function kept(over: Partial<LibrarySkillKept> = {}): LibrarySkillKept {
  return {
    ownerName: 'Ada Lovelace',
    ownerInWorkspace: true,
    keptAt: '2026-12-11T09:00:00Z',
    reason: 'unshared',
    ...over,
  };
}

describe('skill sharing words', () => {
  it('says when a skill changed: relative within a week, then the date', () => {
    expect(skillWhen('2026-12-14T11:59:40Z', NOW)).toBe('just now');
    expect(skillWhen('2026-12-14T10:00:00Z', NOW)).toBe('2 hours ago');
    expect(skillWhen('2026-12-01T10:00:00Z', NOW)).toBe('1 Dec');
    expect(skillWhen('2025-12-01T10:00:00Z', NOW)).toBe('1 Dec 2025');
  });

  it('does not name an owner who left the workspace', () => {
    expect(skillOwnerName({ ownerName: 'Ada Lovelace', ownerInWorkspace: true })).toBe(
      'Ada Lovelace'
    );
    expect(skillOwnerName({ ownerName: 'Ada Lovelace', ownerInWorkspace: false })).toBe(
      'a former member'
    );
    expect(skillOwnerName({ ownerName: null, ownerInWorkspace: true })).toBe('a former member');
    // Search reads the same words, so a name the card hides can't be found by it.
    const theirs = { ownerName: 'Ada Lovelace', ownerInWorkspace: true, canEdit: false };
    expect(skillOwnerSearchText(theirs)).toBe('ada lovelace');
    expect(skillOwnerSearchText({ ...theirs, ownerInWorkspace: false })).toBe('a former member');
    expect(skillOwnerSearchText({ ...theirs, canEdit: true })).toBe('you');
  });

  it("counts other people's agents without naming them", () => {
    const reach = { othersAgentsCount: 3, othersPeopleCount: 2 };
    expect(othersText(reach)).toBe('3 agents of 2 other people');
    expect(othersText(reach, { other: false })).toBe('3 agents of 2 people');
    expect(othersText({ othersAgentsCount: 1, othersPeopleCount: 1 })).toBe(
      '1 agent of 1 other person'
    );
  });

  it("words a card's agent count by whose skill it is and whether it is shared", () => {
    const none = { othersAgentsCount: null, othersPeopleCount: null };
    const card = (over: Partial<Parameters<typeof cardAgentsText>[0]>) =>
      cardAgentsText({
        canEdit: true,
        readVisibility: 'private',
        attachedAgentsCount: 0,
        ...none,
        ...over,
      });
    expect(card({})).toBe('In no agents');
    expect(card({ attachedAgentsCount: 2 })).toBe('In 2 agents');
    expect(card({ readVisibility: 'public' })).toBe('In none of your agents');
    expect(
      card({
        readVisibility: 'public',
        attachedAgentsCount: 1,
        othersAgentsCount: 3,
        othersPeopleCount: 2,
      })
    ).toBe('In 1 of your agents · 3 agents of 2 other people');
    expect(card({ canEdit: false, readVisibility: 'public' })).toBe('Not in your agents');
    expect(card({ canEdit: false, readVisibility: 'public', attachedAgentsCount: 2 })).toBe(
      'In 2 of your agents'
    );
  });

  it('says why a kept copy stopped getting updates', () => {
    expect(keptRowText(kept(), '2026-12-09T08:00:00Z', NOW)).toBe(
      'Ada Lovelace stopped sharing it on 11 Dec. This agent keeps the version from 9 Dec.'
    );
    expect(keptRowText(kept({ reason: 'deleted' }), '2026-12-09T08:00:00Z', NOW)).toBe(
      'Its owner deleted it on 11 Dec. This agent keeps the version from 9 Dec.'
    );
    expect(keptPageText(kept({ reason: 'owner_left', ownerInWorkspace: false }), NOW)).toBe(
      'Its owner left the workspace on 11 Dec. Your agents keep this version, and nobody can change it. Duplicate it to make your own. If its owner comes back and shares it again, your agents go back to the live skill.'
    );
    // Shared again, it comes back on its own, and the page says so.
    expect(keptPageText(kept(), NOW)).toMatch(
      / Duplicate it to make your own\. If Ada Lovelace shares it again, your agents go back to the live skill\.$/
    );
    // Someone who stopped sharing and has since left is not named either.
    expect(keptPageText(kept({ ownerInWorkspace: false }), NOW)).toMatch(
      /^A former member stopped sharing this skill on 11 Dec\./
    );
  });

  it('says why an agent cannot take a skill, allowing old controllers with a warning', () => {
    const skill = { id: 's1', slug: 'release-notes' };
    const base = { skill, attached: [], maxSkillsPerAgent: 2 };
    expect(attachBlock(base)).toBeNull();
    expect(attachBlock({ ...base, attached: [skill] })?.kind).toBe('attached');
    expect(attachBlock({ ...base, attached: [{ id: 's2', slug: 'release-notes' }] })?.text).toBe(
      'already has a skill called release-notes'
    );
    expect(
      attachBlock({
        ...base,
        attached: [
          { id: 's2', slug: 'a' },
          { id: 's3', slug: 'b' },
        ],
      })?.text
    ).toBe('has 2 skills, the most it can have');
    // A server that sent no limit is not second-guessed.
    expect(
      attachBlock({ ...base, maxSkillsPerAgent: null, attached: [{ id: 's2', slug: 'a' }] })
    ).toBeNull();

    // Old-controller warning names the viewer's agent's machine by kind.
    expect(
      outdatedControllerAttachWarning({
        id: 'm1',
        name: 'Studio Mac',
        kind: 'console',
        state: 'online',
      })
    ).toBe(
      "Switch Console on Studio Mac is too old to deliver skills. It'll be attached now and starts working once Switch Console there is updated."
    );
    expect(
      outdatedControllerAttachWarning({
        id: 'm2',
        name: 'Cloud box',
        kind: 'ec2',
        state: 'online',
      })
    ).toBe(
      'Your cloud machine is still on an older version. It updates by itself, and the skill starts working once it has. Nothing to do.'
    );
    expect(
      outdatedControllerAttachWarning({
        id: 'm3',
        name: 'Build Box',
        kind: 'agent_controller',
        state: 'online',
      })
    ).toBe(
      "The agent controller on Build Box is too old to deliver skills. It'll be attached now and starts working once it's updated."
    );
    expect(outdatedControllerAttachWarning(null)).toContain('on its machine');

    expect(
      attachSuccessToast([
        {
          label: 'Ops helper',
          controllerSupportsSkills: false,
          machine: { id: 'm1', name: 'Studio Mac', kind: 'console', state: 'online' },
        },
      ])
    ).toEqual({
      title: 'Attached to Ops helper.',
      description: 'Ops helper gets it once Switch Console on Studio Mac is updated.',
    });
  });

  it('names the agents that got a skill before it stopped being shared', () => {
    expect(stoppedSharingText(['Scout'])).toBe(
      "Attached to Scout before the skill stopped being shared. It keeps a copy, which won't get updates."
    );
    expect(stoppedSharingText(['Scout', 'Triage', 'Ops'])).toMatch(
      /^Attached to Scout, Triage and Ops before .* They keep a copy/
    );
  });

  it('words removing a skill from the workspace, with one agent and with many', () => {
    expect(removeQuestionText('Triage', 1, 1).body).toBe(
      "It will be deleted for its owner and taken off 1 agent belonging to 1 person, including any frozen copies. This can't be undone."
    );
    expect(removeQuestionText('Triage', 5, 3).body).toContain('5 agents belonging to 3 people');
    expect(removeQuestionText('Triage', 0, 0).body).toBe(
      "It will be deleted for its owner. No agents have it. This can't be undone."
    );
  });

  it('tells the owner a skill was removed, and anyone else which agents it came off', () => {
    const notice = { skillTitle: 'Triage', removedAt: '2026-12-14T10:00:00Z' };
    expect(removalNoticeText({ ...notice, wasOwner: true, agents: [] }, NOW)).toBe(
      '"Triage" was removed by a workspace admin on 14 Dec.'
    );
    expect(
      removalNoticeText({ ...notice, wasOwner: false, agents: [{ name: 'Scout' }] }, NOW)
    ).toBe('"Triage" was removed by a workspace admin on 14 Dec. It was on Scout.');
  });

  it('tells the admin when the owner made it private just before the removal', () => {
    expect(removedText('Triage', { sourceDeleted: false, ownerKept: true, ownerName: 'Ada' })).toBe(
      'Ada made "Triage" private just before. It\'s been removed from everyone else\'s agents, including frozen copies; Ada still has it as a private skill.'
    );
  });

  it('never says the owner still has a skill they deleted', () => {
    expect(
      removedText('Triage', { sourceDeleted: false, ownerKept: false, ownerName: 'Ada' })
    ).toBe(
      'Ada deleted "Triage" just before. It\'s been removed from everyone else\'s agents, including frozen copies.'
    );
    expect(removedText('Triage', { sourceDeleted: false, ownerKept: false, ownerName: null })).toBe(
      'Its owner deleted "Triage" just before. It\'s been removed from everyone else\'s agents, including frozen copies.'
    );
  });
});
