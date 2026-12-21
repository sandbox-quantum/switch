import type { OldControllerAgent } from './skill-attach-picker';

/** An agent already holding the skill, shown in the right-hand "Agents with this skill" panel. */
export type SkillPanelAgent = OldControllerAgent & {
  id: string;
  iconUrl: string | null;
  provider: string;
};

/**
 * Jump link shown in the skill page header when the "Agents with this skill"
 * panel stacks below the details (< 860px container width).
 */
export function agentsJumpLinkText(count: number): string {
  return count === 0 ? 'Not in any of your agents ↓' : `In ${count} of your agents ↓`;
}

/** Detail line for a row in the "Agents with this skill" panel: "Claude Code · mac-mini". */
export function skillPanelAgentDetail(agent: SkillPanelAgent): string {
  const place = agent.placeKind === 'cloud' ? 'Switch Cloud' : agent.placeName;
  return [agent.provider, place].filter(Boolean).join(' · ');
}
