import { describe, expect, it } from 'vitest';
import {
  formatAgentChipUses,
  formatAgentSkillUsage,
  formatRelativeUsedAt,
  formatSkillCardUsage,
  formatSkillDetailUsage,
  formatUsageCount,
} from './skill-usage-format';

describe('skill-usage-format', () => {
  const now = new Date(2026, 11, 12, 15, 30, 0); // 12 Dec 2026, 15:30 local
  const oldCreated = new Date(2026, 11, 1, 10, 0, 0).toISOString();
  const newCreated = new Date(2026, 11, 12, 12, 0, 0).toISOString();
  const todayAt0912 = new Date(2026, 11, 12, 9, 12, 0).toISOString();
  const yesterday = new Date(2026, 11, 11, 18, 0, 0).toISOString();
  const dec4 = new Date(2026, 11, 4, 8, 0, 0).toISOString();
  const recentCountedSince = new Date(2026, 11, 10, 0, 0, 0).toISOString();
  const oldCountedSince = new Date(2026, 10, 1, 0, 0, 0).toISOString();

  it('formats counts with rounding for large numbers', () => {
    expect(formatUsageCount(0)).toBe('0');
    expect(formatUsageCount(14)).toBe('14');
    expect(formatUsageCount(1000)).toBe('1k');
    expect(formatUsageCount(1240)).toBe('1.2k');
    expect(formatUsageCount(999_950)).toBe('1M');
    expect(formatUsageCount(1_240_000)).toBe('1.2M');
  });

  it('formats relative dates for today, yesterday, and earlier', () => {
    expect(formatRelativeUsedAt(todayAt0912, now)).toBe('today at 09:12');
    expect(formatRelativeUsedAt(yesterday, now)).toBe('yesterday');
    expect(formatRelativeUsedAt(dec4, now)).toBe('4 Dec');
  });

  it('formats skill card and detail usage lines with counted-since guard', () => {
    expect(formatSkillCardUsage(0, null, newCreated, now, recentCountedSince)).toEqual({
      text: 'New',
      tone: 'muted',
    });
    expect(formatSkillCardUsage(0, null, oldCreated, now, recentCountedSince)).toEqual({
      text: 'No uses since 10 Dec',
      tone: 'muted',
    });
    expect(formatSkillCardUsage(0, null, oldCreated, now, oldCountedSince)).toEqual({
      text: 'Never used in 30 days',
      tone: 'amber',
    });
    expect(formatSkillCardUsage(0, null, oldCreated, now, oldCountedSince, true)).toEqual({
      text: 'Usage not tracked for some agents',
      tone: 'muted',
    });
    expect(formatSkillDetailUsage(0, null, oldCreated, now, recentCountedSince, true)).toEqual({
      text: 'Usage not tracked for some agents',
      tone: 'muted',
    });
    expect(formatSkillCardUsage(1, todayAt0912, oldCreated, now)).toEqual({
      text: 'Used once in 30 days · last used today at 09:12',
      tone: 'muted',
    });
    expect(formatSkillCardUsage(1200, yesterday, oldCreated, now)).toEqual({
      text: 'Used 1.2k times in 30 days · last used yesterday',
      tone: 'muted',
    });
    expect(formatSkillDetailUsage(5, dec4, oldCreated, now)).toEqual({
      text: 'Used 5 times in 30 days · last used 4 Dec',
      tone: 'muted',
    });
  });

  it('formats attached chip uses and per-agent usage lines including untracked providers', () => {
    expect(formatAgentChipUses(0)).toBe('0 uses');
    expect(formatAgentChipUses(1)).toBe('1 use');
    expect(formatAgentChipUses(14)).toBe('14 uses');
    expect(formatAgentChipUses(0, false)).toBe('Usage not tracked for this agent');

    expect(
      formatAgentSkillUsage(0, null, dec4, oldCreated, 'codex-bot', now, oldCountedSince, false)
    ).toEqual({
      text: 'Usage not tracked for this agent',
      tone: 'muted',
    });
    expect(formatAgentSkillUsage(0, null, todayAt0912, oldCreated, 'reviewer', now)).toEqual({
      text: 'New · attached today at 09:12',
      tone: 'muted',
    });
    expect(
      formatAgentSkillUsage(0, null, dec4, oldCreated, 'reviewer', now, recentCountedSince, true)
    ).toEqual({
      text: 'No uses since 10 Dec',
      tone: 'muted',
    });
    expect(
      formatAgentSkillUsage(0, null, dec4, oldCreated, 'reviewer', now, oldCountedSince, true)
    ).toEqual({
      text: 'Never used by reviewer in 30 days',
      tone: 'amber',
    });
    expect(formatAgentSkillUsage(3, yesterday, dec4, oldCreated, 'reviewer', now)).toEqual({
      text: 'Used 3 times by reviewer in 30 days · last used yesterday',
      tone: 'muted',
    });
  });
});
