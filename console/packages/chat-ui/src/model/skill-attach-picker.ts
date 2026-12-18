/** Where a managed agent runs, for grouping old-controller notices. */
export type SkillAttachPlaceKind = 'cloud' | 'console' | 'controller' | 'unknown';

/** Console says "machine" / "cloud machine"; the web dashboard says "device" / "Switch Cloud device". */
export type SkillAttachVocabulary = 'machine' | 'device';

/** Minimal agent fields needed to group old-controller notices in either the picker or the skill panel. */
export type OldControllerAgent = {
  name: string;
  placeName: string | null;
  placeKind: SkillAttachPlaceKind;
  oldController: boolean;
};

/**
 * `"picking"` is for the Attach dialog (before attaching: "won't use it… still be attached");
 * `"attached"` is for the skill page's panel (already attached: "gets it once…").
 */
export type OldControllerNoticeTone = 'picking' | 'attached';

/** An agent offered (or shown as blocked) in the skill Attach picker. */
export type SkillAttachCandidate = OldControllerAgent & {
  id: string;
  /** Unique machine name when different from display `name`, so search matches both. */
  uniqueName?: string | null;
  iconUrl: string | null;
  /** Provider display label (e.g. "Claude Code"), or empty when unknown. */
  provider: string;
  /** Non-null when the agent cannot take the skill (e.g. "Already attached"). */
  blockReason: string | null;
  /** True while this agent's own skill list is still loading (row disabled, other rows stay pickable). */
  loading?: boolean;
};

export type GroupedAttachCandidates = {
  /** Pickable agents whose controller supports skills. */
  ready: SkillAttachCandidate[];
  /** Agents whose own skill list is still loading (disabled with "Checking…", not under "Can't attach"). */
  checking: SkillAttachCandidate[];
  /** Pickable agents whose controller needs an update before it can use skills. */
  waiting: SkillAttachCandidate[];
  /** Flat keyboard-navigable order: `ready` followed by `waiting`. */
  pickable: SkillAttachCandidate[];
  /** Agents that cannot take the skill, shown greyed out with their reason. */
  blocked: SkillAttachCandidate[];
};

export type OldControllerNotice =
  | { kind: 'single'; headline: string }
  | { kind: 'multiple'; headline: string; items: { key: string; names: string; text: string }[] };

const capitalised = (text: string) =>
  text.length > 0 ? text.charAt(0).toUpperCase() + text.slice(1) : '';

/** "Scout", "Scout and Ops", "Scout, Ops and Triage". */
export function listedNames(names: readonly string[]): string {
  if (names.length <= 1) return names[0] ?? '';
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}

/** Capitalise a block reason from `attachBlock` for a dropdown detail line. */
export function formatAttachBlockReason(reason: string): string {
  return capitalised(reason);
}

/** Detail line for a pickable agent row: "Claude Code · mac-mini" or "Claude Code · Switch Cloud". */
export function skillAttachCandidateDetail(candidate: SkillAttachCandidate): string {
  const place = candidate.placeKind === 'cloud' ? 'Switch Cloud' : candidate.placeName;
  return [candidate.provider, place].filter(Boolean).join(' · ');
}

function matchesQuery(candidate: SkillAttachCandidate, needle: string): boolean {
  if (needle === '') return true;
  const place = candidate.placeKind === 'cloud' ? 'Switch Cloud' : (candidate.placeName ?? '');
  const haystack = [
    candidate.name,
    candidate.uniqueName ?? '',
    candidate.provider,
    place,
    candidate.blockReason ?? '',
  ]
    .join('\n')
    .toLowerCase();
  return haystack.includes(needle);
}

/**
 * Filter and group candidates for the Attach picker dropdown:
 * 1. Ready agents (pickable)
 * 2. Old-controller agents (still pickable, grouped under one header)
 * 3. Blocked agents (greyed out, non-pickable)
 * Already-picked agents are excluded from all groups.
 */
export function groupAttachCandidates(
  candidates: readonly SkillAttachCandidate[],
  pickedIds: readonly string[],
  query: string
): GroupedAttachCandidates {
  const pickedSet = new Set(pickedIds);
  const needle = query.trim().toLowerCase();
  const ready: SkillAttachCandidate[] = [];
  const checking: SkillAttachCandidate[] = [];
  const waiting: SkillAttachCandidate[] = [];
  const blocked: SkillAttachCandidate[] = [];

  for (const candidate of candidates) {
    if (pickedSet.has(candidate.id)) continue;
    if (!matchesQuery(candidate, needle)) continue;
    if (candidate.loading) {
      checking.push(candidate);
    } else if (candidate.blockReason !== null) {
      blocked.push(candidate);
    } else if (candidate.oldController) {
      waiting.push(candidate);
    } else {
      ready.push(candidate);
    }
  }

  return {
    ready,
    checking,
    waiting,
    pickable: [...ready, ...waiting],
    blocked,
  };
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

function placeKey(agent: OldControllerAgent): string {
  if (agent.placeKind === 'cloud') return 'cloud';
  return `${agent.placeKind}:${agent.placeName ?? ''}`;
}

/**
 * Build one grouped amber notice for agents whose controller is too old to
 * deliver skills yet, grouped by machine/device. Returns null when none have an
 * old controller.
 */
export function groupOldControllerNotice(
  agents: readonly OldControllerAgent[],
  vocabulary: SkillAttachVocabulary,
  tone: OldControllerNoticeTone = 'picking'
): OldControllerNotice | null {
  const waiting = agents.filter((agent) => agent.oldController);
  if (waiting.length === 0) return null;

  const words = VOCABULARY[vocabulary];
  const groups = new Map<string, { sample: OldControllerAgent; names: string[] }>();
  for (const agent of waiting) {
    const key = placeKey(agent);
    const existing = groups.get(key);
    if (existing) {
      existing.names.push(agent.name);
    } else {
      groups.set(key, { sample: agent, names: [agent.name] });
    }
  }

  if (groups.size === 1) {
    const group = [...groups.values()][0];
    const who = listedNames(group.names);
    const place = group.sample.placeName || words.fallbackPlace;
    if (tone === 'attached') {
      const verb = group.names.length === 1 ? 'gets' : 'get';
      const tail =
        group.sample.placeKind === 'cloud'
          ? `once ${words.cloudPlace} updates by itself.`
          : group.sample.placeKind === 'console'
            ? `once Switch Console on ${place} is updated.`
            : group.sample.placeKind === 'unknown'
              ? `once ${place} is updated.`
              : `once the agent controller on ${place} is updated.`;
      return { kind: 'single', headline: `${who} ${verb} it ${tail}` };
    }
    const tail =
      group.sample.placeKind === 'cloud'
        ? `until ${words.cloudPlace} updates, which it does by itself.`
        : group.sample.placeKind === 'console'
          ? `until Switch Console on ${place} is updated.`
          : group.sample.placeKind === 'unknown'
            ? `until ${place} is updated.`
            : `until the agent controller on ${place} is updated.`;
    const still =
      group.names.length === 1 ? "It'll still be attached now." : "They'll still be attached now.";
    return {
      kind: 'single',
      headline: `${who} won't use it ${tail} ${still}`,
    };
  }

  const items = [...groups.entries()].map(([key, group]) => {
    const place = group.sample.placeName || words.fallbackPlace;
    const text =
      group.sample.placeKind === 'cloud'
        ? `${capitalised(words.cloudPlace)} updates by itself. Nothing to do.`
        : group.sample.placeKind === 'console'
          ? `Switch Console on ${place} needs updating.`
          : group.sample.placeKind === 'unknown'
            ? `${capitalised(place)} needs updating.`
            : `The agent controller on ${place} needs updating.`;
    return { key, names: listedNames(group.names), text };
  });

  const headline =
    tone === 'attached'
      ? `${waiting.length} of these won't use it until their ${words.placeWord} is updated.`
      : `${waiting.length} of these won't use it until their ${words.placeWord} is updated. They'll still be attached now.`;

  return {
    kind: 'multiple',
    headline,
    items,
  };
}
