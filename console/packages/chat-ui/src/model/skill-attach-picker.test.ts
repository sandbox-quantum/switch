import { describe, expect, it } from 'vitest';
import {
  formatAttachBlockReason,
  groupAttachCandidates,
  groupOldControllerNotice,
  type SkillAttachCandidate,
  skillAttachCandidateDetail,
} from './skill-attach-picker';

function agent(
  over: Partial<SkillAttachCandidate> & { id: string; name: string }
): SkillAttachCandidate {
  return {
    iconUrl: null,
    provider: 'Claude Code',
    placeName: 'mac-mini',
    placeKind: 'controller',
    oldController: false,
    blockReason: null,
    ...over,
  };
}

describe('groupAttachCandidates', () => {
  const all = [
    agent({
      id: 'writer',
      name: 'Release writer',
      placeName: 'simon-laptop',
      placeKind: 'console',
    }),
    agent({ id: 'scout', name: 'Scout', placeName: 'mac-mini', oldController: true }),
    agent({
      id: 'buddy',
      name: 'switch-buddy',
      placeName: null,
      placeKind: 'cloud',
      oldController: true,
    }),
    agent({ id: 'docs', name: 'Docs helper', blockReason: 'Already attached' }),
    agent({
      id: 'lint',
      name: 'Linter',
      uniqueName: 'lint-bot',
      blockReason: 'Already has a skill called pr-review',
    }),
  ];

  it('orders ready, then old-controller, then blocked, and excludes already-picked agents', () => {
    const grouped = groupAttachCandidates(all, ['writer'], '');
    expect(grouped.ready.map((a) => a.id)).toEqual([]);
    expect(grouped.waiting.map((a) => a.id)).toEqual(['scout', 'buddy']);
    expect(grouped.pickable.map((a) => a.id)).toEqual(['scout', 'buddy']);
    expect(grouped.blocked.map((a) => a.id)).toEqual(['docs', 'lint']);
  });

  it('keeps ready before waiting in flat pickable order for keyboard navigation', () => {
    const grouped = groupAttachCandidates(all, [], '');
    expect(grouped.pickable.map((a) => a.id)).toEqual(['writer', 'scout', 'buddy']);
  });

  it('matches query across display name, unique name, provider, and Switch Cloud', () => {
    expect(groupAttachCandidates(all, [], 'lint-bot').blocked.map((a) => a.id)).toEqual(['lint']);
    expect(groupAttachCandidates(all, [], 'switch cloud').waiting.map((a) => a.id)).toEqual([
      'buddy',
    ]);
    expect(groupAttachCandidates(all, [], 'simon-laptop').ready.map((a) => a.id)).toEqual([
      'writer',
    ]);
  });
});

describe('groupOldControllerNotice', () => {
  const writer = agent({ id: 'writer', name: 'Release writer', oldController: false });
  const scout = agent({
    id: 'scout',
    name: 'Scout',
    placeName: 'mac-mini',
    placeKind: 'controller',
    oldController: true,
  });
  const ops = agent({
    id: 'ops',
    name: 'Ops',
    placeName: 'mac-mini',
    placeKind: 'controller',
    oldController: true,
  });
  const triage = agent({
    id: 'triage',
    name: 'Triage',
    placeName: 'studio',
    placeKind: 'console',
    oldController: true,
  });
  const buddy = agent({
    id: 'buddy',
    name: 'switch-buddy',
    placeName: null,
    placeKind: 'cloud',
    oldController: true,
  });

  it('returns null when no picked agent has an old controller', () => {
    expect(groupOldControllerNotice([writer], 'machine')).toBeNull();
    expect(groupOldControllerNotice([], 'device')).toBeNull();
  });

  it('returns one sentence when all picked old-controller agents share a machine', () => {
    expect(groupOldControllerNotice([writer, scout, ops], 'machine')).toEqual({
      kind: 'single',
      headline:
        "Scout and Ops won't use it until the agent controller on mac-mini is updated. They'll still be attached now.",
    });
    expect(groupOldControllerNotice([triage], 'machine')).toEqual({
      kind: 'single',
      headline:
        "Triage won't use it until Switch Console on studio is updated. It'll still be attached now.",
    });
    expect(groupOldControllerNotice([buddy], 'device')).toEqual({
      kind: 'single',
      headline:
        "switch-buddy won't use it until your Switch Cloud device updates, which it does by itself. It'll still be attached now.",
    });
  });

  it('groups by place with one bullet per machine/device when spanning multiple places', () => {
    const consoleNotice = groupOldControllerNotice([writer, scout, ops, triage, buddy], 'machine');
    expect(consoleNotice).toEqual({
      kind: 'multiple',
      headline:
        "4 of these won't use it until their machine is updated. They'll still be attached now.",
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
          text: 'Your cloud machine updates by itself. Nothing to do.',
        },
      ],
    });

    const webNotice = groupOldControllerNotice([scout, buddy], 'device');
    expect(webNotice).toEqual({
      kind: 'multiple',
      headline:
        "2 of these won't use it until their device is updated. They'll still be attached now.",
      items: [
        {
          key: 'controller:mac-mini',
          names: 'Scout',
          text: 'The agent controller on mac-mini needs updating.',
        },
        {
          key: 'cloud',
          names: 'switch-buddy',
          text: 'Your Switch Cloud device updates by itself. Nothing to do.',
        },
      ],
    });
  });

  it('uses already-attached wording for the skill page panel when tone is "attached"', () => {
    expect(groupOldControllerNotice([writer, scout, ops], 'machine', 'attached')).toEqual({
      kind: 'single',
      headline: 'Scout and Ops get it once the agent controller on mac-mini is updated.',
    });
    expect(groupOldControllerNotice([triage], 'machine', 'attached')).toEqual({
      kind: 'single',
      headline: 'Triage gets it once Switch Console on studio is updated.',
    });
    const unknownPlace = agent({
      id: 'mystery',
      name: 'Mystery',
      placeName: null,
      placeKind: 'unknown',
      oldController: true,
    });
    expect(groupOldControllerNotice([unknownPlace], 'device', 'attached')).toEqual({
      kind: 'single',
      headline: 'Mystery gets it once its device is updated.',
    });
    expect(groupOldControllerNotice([buddy], 'device', 'attached')).toEqual({
      kind: 'single',
      headline: 'switch-buddy gets it once your Switch Cloud device updates by itself.',
    });
    expect(groupOldControllerNotice([scout, buddy], 'device', 'attached')).toEqual({
      kind: 'multiple',
      headline: "2 of these won't use it until their device is updated.",
      items: [
        {
          key: 'controller:mac-mini',
          names: 'Scout',
          text: 'The agent controller on mac-mini needs updating.',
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

describe('detail & block formatting', () => {
  it('formats candidate detail and capitalises block reasons', () => {
    expect(
      skillAttachCandidateDetail(agent({ id: 'a', name: 'A', provider: 'Codex', placeName: 'box' }))
    ).toBe('Codex · box');
    expect(
      skillAttachCandidateDetail(
        agent({ id: 'b', name: 'B', provider: 'Claude Code', placeKind: 'cloud', placeName: null })
      )
    ).toBe('Claude Code · Switch Cloud');
    expect(formatAttachBlockReason('already attached')).toBe('Already attached');
  });

  it('keeps loading rows non-pickable while ready rows stay pickable', () => {
    const ready = agent({ id: 'r1', name: 'Ready' });
    const checking = agent({ id: 'r2', name: 'Checking', loading: true });
    const grouped = groupAttachCandidates([ready, checking], [], '');
    expect(grouped.pickable.map((c) => c.id)).toEqual(['r1']);
    expect(grouped.checking.map((c) => c.id)).toEqual(['r2']);
    expect(grouped.blocked.map((c) => c.id)).toEqual([]);
  });
});
