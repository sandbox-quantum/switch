/** Where a managed agent runs, for grouping old-controller notices. */
export type SkillAttachPlaceKind = 'cloud' | 'console' | 'controller';

/** Console says "machine" / "cloud machine"; the web dashboard says "device" / "Switch Cloud device". */
export type SkillAttachVocabulary = 'machine' | 'device';

/** An agent offered (or shown as blocked) in the skill Attach picker. */
export type SkillAttachCandidate = {
  id: string;
  name: string;
  /** Unique machine name when different from display `name`, so search matches both. */
  uniqueName?: string | null;
  iconUrl: string | null;
  /** Provider display label (e.g. "Claude Code"), or empty when unknown. */
  provider: string;
  /** Machine/device name (e.g. "mac-mini"), or null when unknown or cloud. */
  placeName: string | null;
  placeKind: SkillAttachPlaceKind;
  /** True when the agent's controller is too old to deliver skills yet. */
  oldController: boolean;
  /** Non-null when the agent cannot take the skill (e.g. "Already attached"). */
  blockReason: string | null;
};

export type GroupedAttachCandidates = {
  /** Pickable agents whose controller supports skills. */
  ready: SkillAttachCandidate[];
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
  const waiting: SkillAttachCandidate[] = [];
  const blocked: SkillAttachCandidate[] = [];

  for (const candidate of candidates) {
    if (pickedSet.has(candidate.id)) continue;
    if (!matchesQuery(candidate, needle)) continue;
    if (candidate.blockReason !== null) {
      blocked.push(candidate);
    } else if (candidate.oldController) {
      waiting.push(candidate);
    } else {
      ready.push(candidate);
    }
  }

  return {
    ready,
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

function placeKey(candidate: SkillAttachCandidate): string {
  if (candidate.placeKind === 'cloud') return 'cloud';
  return `${candidate.placeKind}:${candidate.placeName ?? ''}`;
}

/**
 * Build one grouped amber notice for picked agents whose controller is too old
 * to deliver skills yet, grouped by machine/device. Returns null when no picked
 * agent has an old controller.
 */
export function groupOldControllerNotice(
  picked: readonly SkillAttachCandidate[],
  vocabulary: SkillAttachVocabulary
): OldControllerNotice | null {
  const waiting = picked.filter((candidate) => candidate.oldController);
  if (waiting.length === 0) return null;

  const words = VOCABULARY[vocabulary];
  const groups = new Map<string, { sample: SkillAttachCandidate; names: string[] }>();
  for (const candidate of waiting) {
    const key = placeKey(candidate);
    const existing = groups.get(key);
    if (existing) {
      existing.names.push(candidate.name);
    } else {
      groups.set(key, { sample: candidate, names: [candidate.name] });
    }
  }

  if (groups.size === 1) {
    const group = [...groups.values()][0];
    const who = listedNames(group.names);
    const place = group.sample.placeName || words.fallbackPlace;
    const tail =
      group.sample.placeKind === 'cloud'
        ? `until ${words.cloudPlace} updates, which it does by itself.`
        : group.sample.placeKind === 'console'
          ? `until Switch Console on ${place} is updated.`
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
          : `The agent controller on ${place} needs updating.`;
    return { key, names: listedNames(group.names), text };
  });

  return {
    kind: 'multiple',
    headline: `${waiting.length} of these won't use it until their ${words.placeWord} is updated. They'll still be attached now.`,
    items,
  };
}
