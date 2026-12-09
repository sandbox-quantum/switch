import { describe, expect, it } from 'vitest';
import type { RuleSuggestion } from './console-links';
import { ownerAndMyAgentsPolicy } from './owner-policy';
import { resolveRuleSuggestion } from './rule-suggestion';

const CHOICES = {
  rooms: [
    { id: 'r-1', label: 'general' },
    { id: 'r-2', label: 'ops' },
  ],
  roomGroups: [{ id: 'g-1', label: 'Incidents' }],
  users: [
    { id: 'u-1', label: 'sam' },
    { id: 'u-2', label: 'Ada' },
    { id: 'u-3', label: 'kim' },
    { id: 'u-4', label: 'kim' },
  ],
  agents: [{ id: 'a-2', label: 'planner' }],
};
const OWNER = { readOnly: false, canWiden: true };

const suggest = (rule: Partial<RuleSuggestion>) => ({
  users: [],
  usernames: [],
  agents: [],
  anyone: false,
  rooms: [],
  roomGroups: [],
  ...rule,
});

describe('resolveRuleSuggestion', () => {
  it('lets anyone in, in the room groups given', () => {
    expect(
      resolveRuleSuggestion(
        suggest({ anyone: true, roomGroups: ['g-1'] }),
        CHOICES,
        ownerAndMyAgentsPolicy(),
        OWNER
      )
    ).toEqual({
      ok: true,
      suggestion: {
        rule: {
          rooms: '*',
          room_groups: ['g-1'],
          users: '*',
          agents: '*',
          owner: false,
          owner_agents: false,
        },
        subjects: [],
        rooms: [],
        roomGroups: ['Incidents'],
      },
    });
  });

  it('refuses a room group the workspace does not have', () => {
    expect(
      resolveRuleSuggestion(
        suggest({ anyone: true, roomGroups: ['g-9'] }),
        CHOICES,
        ownerAndMyAgentsPolicy(),
        OWNER
      )
    ).toEqual({ ok: false, reasons: ['No room group with the id "g-9" is in this workspace.'] });
  });

  it('turns ids and usernames into a rule naming them, in the rooms given', () => {
    expect(
      resolveRuleSuggestion(
        suggest({ users: ['u-1'], usernames: ['@ada'], agents: ['a-2'], rooms: ['r-2'] }),
        CHOICES,
        ownerAndMyAgentsPolicy(),
        OWNER
      )
    ).toEqual({
      ok: true,
      suggestion: {
        rule: {
          rooms: ['r-2'],
          room_groups: '*',
          users: ['u-1', 'u-2'],
          agents: ['a-2'],
          owner: false,
          owner_agents: false,
        },
        subjects: ['sam', 'Ada', 'planner'],
        rooms: ['ops'],
        roomGroups: [],
      },
    });
  });

  it('is for every room when it names none, and names someone named twice once', () => {
    const result = resolveRuleSuggestion(
      suggest({ users: ['u-1'], usernames: ['SAM'] }),
      CHOICES,
      ownerAndMyAgentsPolicy(),
      OWNER
    );
    expect(result).toMatchObject({
      ok: true,
      suggestion: { rule: { rooms: '*', users: ['u-1'] }, subjects: ['sam'], rooms: [] },
    });
  });

  it('refuses, with every reason, a rule naming what is not here or cannot be told apart', () => {
    expect(
      resolveRuleSuggestion(
        suggest({ users: ['u-9'], usernames: ['kim', 'nobody'], agents: ['a-9'], rooms: ['r-9'] }),
        CHOICES,
        ownerAndMyAgentsPolicy(),
        OWNER
      )
    ).toEqual({
      ok: false,
      reasons: [
        'No chat account with the id "u-9" is in this workspace.',
        '2 chat accounts in this workspace are named "kim", so the link cannot say which one it means.',
        'No chat account named "nobody" is in this workspace.',
        'No agent with the id "a-9" is in this workspace.',
        'No room with the id "r-9" is in this workspace.',
      ],
    });
  });

  it('refuses a rule for an agent anyone may already talk to', () => {
    for (const saved of [null, { rules: [] }]) {
      expect(
        resolveRuleSuggestion(suggest({ users: ['u-1'] }), CHOICES, saved, OWNER)
      ).toMatchObject({ ok: false, reasons: [expect.stringMatching(/can already talk to it/)] });
    }
  });

  it('refuses someone who may not change the policy, or may not let more in', () => {
    const rule = suggest({ users: ['u-1'] });
    expect(
      resolveRuleSuggestion(rule, CHOICES, ownerAndMyAgentsPolicy(), {
        readOnly: true,
        canWiden: false,
      })
    ).toEqual({ ok: false, reasons: ["You can't change who can talk to this agent."] });
    expect(
      resolveRuleSuggestion(rule, CHOICES, ownerAndMyAgentsPolicy(), {
        readOnly: false,
        canWiden: false,
      })
    ).toEqual({
      ok: false,
      reasons: ['Only its owner can let more people or agents talk to this agent.'],
    });
  });
});
