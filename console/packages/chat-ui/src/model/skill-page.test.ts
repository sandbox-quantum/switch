import { describe, expect, it } from 'vitest';
import { agentsJumpLinkText, type SkillPanelAgent, skillPanelAgentDetail } from './skill-page';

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
