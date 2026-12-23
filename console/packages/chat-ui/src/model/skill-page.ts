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

/** The stacked jump link once the panel has rooms too: "Attached to 2 agents, 1 room". */
export function attachedJumpLinkText(agents: number, rooms: number): string {
  const parts = [
    agents > 0 ? `${agents} ${agents === 1 ? 'agent' : 'agents'}` : null,
    rooms > 0 ? `${rooms} ${rooms === 1 ? 'room' : 'rooms'}` : null,
  ].filter(Boolean);
  return parts.length === 0 ? 'Not attached yet ↓' : `Attached to ${parts.join(', ')} ↓`;
}

/** Detail line for a row in the "Agents with this skill" panel: "Claude Code · mac-mini". */
export function skillPanelAgentDetail(agent: SkillPanelAgent): string {
  const place = agent.placeKind === 'cloud' ? 'Switch Cloud' : agent.placeName;
  return [agent.provider, place].filter(Boolean).join(' · ');
}
