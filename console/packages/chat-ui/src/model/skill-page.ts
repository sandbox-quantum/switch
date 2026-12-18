import {
  listedNames,
  type OldControllerNotice,
  type SkillAttachPlaceKind,
  type SkillAttachVocabulary,
} from './skill-attach-picker';

/** An agent already holding the skill, shown in the right-hand "Agents with this skill" panel. */
export type SkillPanelAgent = {
  id: string;
  name: string;
  iconUrl: string | null;
  provider: string;
  placeName: string | null;
  placeKind: SkillAttachPlaceKind;
  oldController: boolean;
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

const VOCABULARY = {
  machine: {
    placeWord: 'machine',
    cloudPlace: 'your cloud machine',
    fallbackPlace: 'its machine',
  },
  device: {
    placeWord: 'device',
    cloudPlace: 'your Switch Cloud device',
    fallbackPlace: 'its device',
  },
} as const;

const capitalised = (text: string) =>
  text.length > 0 ? text.charAt(0).toUpperCase() + text.slice(1) : '';

function placeKey(agent: SkillPanelAgent): string {
  if (agent.placeKind === 'cloud') return 'cloud';
  return `${agent.placeKind}:${agent.placeName ?? ''}`;
}

/**
 * One grouped amber notice under the "Agents with this skill" list when any
 * attached agent's controller is too old to deliver skills yet, grouped by
 * machine/device.
 */
export function groupPanelOldControllerNotice(
  agents: readonly SkillPanelAgent[],
  vocabulary: SkillAttachVocabulary
): OldControllerNotice | null {
  const waiting = agents.filter((agent) => agent.oldController);
  if (waiting.length === 0) return null;

  const words = VOCABULARY[vocabulary];
  const groups = new Map<string, { sample: SkillPanelAgent; names: string[] }>();
  for (const agent of waiting) {
    const key = placeKey(agent);
    const existing = groups.get(key);
    if (existing) existing.names.push(agent.name);
    else groups.set(key, { sample: agent, names: [agent.name] });
  }

  if (groups.size === 1) {
    const group = [...groups.values()][0];
    const who = listedNames(group.names);
    const verb = group.names.length === 1 ? 'gets' : 'get';
    const place = group.sample.placeName || words.fallbackPlace;
    const tail =
      group.sample.placeKind === 'cloud'
        ? `once ${words.cloudPlace} updates by itself.`
        : group.sample.placeKind === 'console'
          ? `once Switch Console on ${place} is updated.`
          : `once the agent controller on ${place} is updated.`;
    return {
      kind: 'single',
      headline: `${who} ${verb} it ${tail}`,
    };
  }

  const items = [...groups.entries()].map(([key, group]) => {
    const place = group.sample.placeName || words.fallbackPlace;
    const text =
      group.sample.placeKind === 'cloud'
        ? `${capitalised(words.cloudPlace)} updates by itself. Nothing to do.`
        : group.sample.placeKind === 'console'
          ? `Switch Console on ${place} needs updating.`
          : `The agent controller on ${place} needs updating.`;
    return { key, names: listedNames(group.names), text };
  });

  return {
    kind: 'multiple',
    headline: `${waiting.length} of these won't use it until their ${words.placeWord} is updated.`,
    items,
  };
}
