import { describe, expect, it } from 'vitest';
import {
  agentsJumpLinkText,
  groupPanelOldControllerNotice,
  type SkillPanelAgent,
  skillPanelAgentDetail,
} from './skill-page';

function agent(over: Partial<SkillPanelAgent> & { id: string; name: string }): SkillPanelAgent {
  return {
    iconUrl: null,
    provider: 'Claude Code',
    placeName: 'mac-mini',
    placeKind: 'controller',
    oldController: false,
    ...over,
  };
}

describe('agentsJumpLinkText', () => {
  it('formats zero and positive counts for the stacked header jump link', () => {
    expect(agentsJumpLinkText(0)).toBe('Not in any of your agents ↓');
    expect(agentsJumpLinkText(1)).toBe('In 1 of your agents ↓');
    expect(agentsJumpLinkText(4)).toBe('In 4 of your agents ↓');
  });
});

describe('groupPanelOldControllerNotice', () => {
  const ready = agent({ id: 'w', name: 'Release writer', oldController: false });
  const scout = agent({ id: 's', name: 'Scout', placeName: 'mac-mini', oldController: true });
  const ops = agent({ id: 'o', name: 'Ops', placeName: 'mac-mini', oldController: true });
  const triage = agent({
    id: 't',
    name: 'Triage',
    placeName: 'studio',
    placeKind: 'console',
    oldController: true,
  });
  const buddy = agent({
    id: 'b',
    name: 'switch-buddy',
    placeName: null,
    placeKind: 'cloud',
    oldController: true,
  });

  it('returns null when no attached agent has an old controller', () => {
    expect(groupPanelOldControllerNotice([ready], 'machine')).toBeNull();
  });

  it('groups agents on one machine into a single sentence', () => {
    expect(groupPanelOldControllerNotice([ready, scout, ops], 'machine')).toEqual({
      kind: 'single',
      headline: 'Scout and Ops get it once the agent controller on mac-mini is updated.',
    });
    expect(groupPanelOldControllerNotice([triage], 'machine')).toEqual({
      kind: 'single',
      headline: 'Triage gets it once Switch Console on studio is updated.',
    });
    expect(groupPanelOldControllerNotice([buddy], 'device')).toEqual({
      kind: 'single',
      headline: 'switch-buddy gets it once your Switch Cloud device updates by itself.',
    });
  });

  it('groups across multiple places using machine vs device vocabulary', () => {
    expect(groupPanelOldControllerNotice([scout, ops, triage, buddy], 'device')).toEqual({
      kind: 'multiple',
      headline: "4 of these won't use it until their device is updated.",
      items: [
        {
          key: 'controller:mac-mini',
          names: 'Scout and Ops',
          text: 'The agent controller on mac-mini needs updating.',
        },
        {
          key: 'console:studio',
          names: 'Triage',
          text: 'Switch Console on studio needs updating.',
        },
        {
          key: 'cloud',
          names: 'switch-buddy',
          text: 'Your Switch Cloud device updates by itself. Nothing to do.',
        },
      ],
    });
  });
});

describe('skillPanelAgentDetail', () => {
  it('formats provider and place', () => {
    expect(
      skillPanelAgentDetail(agent({ id: 'a', name: 'A', provider: 'Codex', placeName: 'box' }))
    ).toBe('Codex · box');
    expect(
      skillPanelAgentDetail(
        agent({ id: 'b', name: 'B', provider: 'Claude Code', placeKind: 'cloud', placeName: null })
      )
    ).toBe('Claude Code · Switch Cloud');
    expect(
      skillPanelAgentDetail(agent({ id: 'c', name: 'C', provider: '', placeName: null }))
    ).toBe('');
  });
});
