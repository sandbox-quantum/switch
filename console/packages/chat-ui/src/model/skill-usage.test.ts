import { describe, expect, it } from 'vitest';
import {
  formatAgentSkillUsage,
  formatAttachedAgentUses,
  formatCompactUsageCount,
  formatRelativeUsageTime,
  formatSkillUsageSummary,
  formatSkillUsageTableCell,
} from './skill-usage';

describe('skill-usage formatting', () => {
  const now = new Date(2026, 11, 14, 15, 30, 0); // 14 Dec 2026 15:30 local

  it('compacts large counts and avoids 1000k edge', () => {
    expect(formatCompactUsageCount(0)).toBe('0');
    expect(formatCompactUsageCount(14)).toBe('14');
    expect(formatCompactUsageCount(999)).toBe('999');
    expect(formatCompactUsageCount(1000)).toBe('1k');
    expect(formatCompactUsageCount(1240)).toBe('1.2k');
    expect(formatCompactUsageCount(999_949)).toBe('999.9k');
    expect(formatCompactUsageCount(999_950)).toBe('1M');
    expect(formatCompactUsageCount(999_999)).toBe('1M');
    expect(formatCompactUsageCount(1_250_000)).toBe('1.3M');
  });

  it('formats relative dates for today, yesterday, and older dates', () => {
    const today = new Date(2026, 11, 14, 9, 5, 0).toISOString();
    const yesterday = new Date(2026, 11, 13, 18, 0, 0).toISOString();
    const older = new Date(2026, 11, 4, 10, 0, 0).toISOString();

    expect(formatRelativeUsageTime(today, now)).toBe('today at 09:05');
    expect(formatRelativeUsageTime(today, now, { includeTimeToday: false })).toBe('today');
    expect(formatRelativeUsageTime(yesterday, now)).toBe('yesterday');
    expect(formatRelativeUsageTime(older, now)).toBe('4 Dec');
    expect(formatRelativeUsageTime(null, now)).toBeNull();
  });

  it('formats card/detail usage summaries and hides missing fields', () => {
    const twoHoursAgo = new Date(now.getTime() - 2 * 60 * 60 * 1000).toISOString();
    const fiveDaysAgo = new Date(now.getTime() - 5 * 24 * 60 * 60 * 1000).toISOString();
    const todayMorning = new Date(2026, 11, 14, 11, 15, 0).toISOString();

    expect(formatSkillUsageSummary({ count: null, createdAt: fiveDaysAgo, now })).toBeNull();
    // Skill with only untracked (e.g. Codex) agents hides zero-use summary,
    // while a skill with 0 agents keeps "Never used in 30 days" and non-zero loads still show.
    expect(
      formatSkillUsageSummary({
        count: 0,
        createdAt: fiveDaysAgo,
        attachedAgentsCount: 1,
        hasTrackedAgents: false,
        now,
      })
    ).toBeNull();
    expect(
      formatSkillUsageSummary({
        count: 0,
        createdAt: fiveDaysAgo,
        attachedAgentsCount: 0,
        hasTrackedAgents: false,
        now,
      })
    ).toEqual({
      text: 'Never used in 30 days',
      tone: 'amber',
    });
    expect(
      formatSkillUsageSummary({
        count: 1,
        lastUsedAt: todayMorning,
        attachedAgentsCount: 1,
        hasTrackedAgents: false,
        now,
      })
    ).toEqual({
      text: 'Used once in 30 days · last used today at 11:15',
      tone: 'default',
    });
    expect(formatSkillUsageSummary({ count: 0, createdAt: twoHoursAgo, now })).toEqual({
      text: 'New',
      tone: 'muted',
    });
    expect(formatSkillUsageSummary({ count: 0, createdAt: fiveDaysAgo, now })).toEqual({
      text: 'Never used in 30 days',
      tone: 'amber',
    });
    expect(formatSkillUsageSummary({ count: 1, lastUsedAt: todayMorning, now })).toEqual({
      text: 'Used once in 30 days · last used today at 11:15',
      tone: 'default',
    });
    expect(
      formatSkillUsageSummary({
        count: 1200,
        lastUsedAt: todayMorning,
        now,
        separator: 'comma',
      })
    ).toEqual({
      text: 'Used 1.2k times in 30 days, last used today at 11:15',
      tone: 'default',
    });
  });

  it('formats per-agent skill panel usage, hides untracked/missing, and drops createdAt fallback', () => {
    const twoHoursAgo = new Date(now.getTime() - 2 * 60 * 60 * 1000).toISOString();
    const fiveDaysAgo = new Date(now.getTime() - 5 * 24 * 60 * 60 * 1000).toISOString();
    const yesterday = new Date(2026, 11, 13, 12, 0, 0).toISOString();

    expect(
      formatAgentSkillUsage({
        count: 0,
        agentName: 'codex-bot',
        attachedAt: fiveDaysAgo,
        usageTracked: false,
        now,
      })
    ).toBeNull();
    expect(
      formatAgentSkillUsage({
        count: null,
        agentName: 'triage-bot',
        attachedAt: fiveDaysAgo,
        now,
      })
    ).toBeNull();
    expect(
      formatAgentSkillUsage({
        count: 0,
        agentName: 'triage-bot',
        attachedAt: null,
        now,
      })
    ).toBeNull();
    expect(
      formatAgentSkillUsage({
        count: 0,
        agentName: 'triage-bot',
        attachedAt: twoHoursAgo,
        now,
      })
    ).toEqual({
      text: 'New · attached today at 13:30',
      tone: 'muted',
    });
    expect(
      formatAgentSkillUsage({
        count: 0,
        agentName: 'triage-bot',
        attachedAt: fiveDaysAgo,
        now,
      })
    ).toEqual({
      text: 'Never used by triage-bot in 30 days',
      tone: 'amber',
    });
    expect(
      formatAgentSkillUsage({
        count: 1,
        agentName: 'triage-bot',
        lastUsedAt: yesterday,
        now,
      })
    ).toEqual({
      text: 'Used once by triage-bot in 30 days · last yesterday',
      tone: 'default',
    });
    expect(
      formatAgentSkillUsage({
        count: 14,
        agentName: 'triage-bot',
        lastUsedAt: yesterday,
        now,
      })
    ).toEqual({
      text: 'Used 14 times by triage-bot in 30 days · last yesterday',
      tone: 'default',
    });
  });

  it('formats web table cells and attached agent chip counts', () => {
    const twoHoursAgo = new Date(now.getTime() - 2 * 60 * 60 * 1000).toISOString();
    const fiveDaysAgo = new Date(now.getTime() - 5 * 24 * 60 * 60 * 1000).toISOString();
    const todayMorning = new Date(2026, 11, 14, 11, 15, 0).toISOString();

    expect(formatSkillUsageTableCell({ count: null, createdAt: fiveDaysAgo, now })).toBeNull();
    expect(
      formatSkillUsageTableCell({
        count: 0,
        createdAt: fiveDaysAgo,
        attachedAgentsCount: 2,
        hasTrackedAgents: false,
        now,
      })
    ).toBeNull();
    expect(formatSkillUsageTableCell({ count: 14, lastUsedAt: todayMorning, now })).toEqual({
      text: '14 · last today',
      tone: 'default',
    });
    expect(formatSkillUsageTableCell({ count: 0, createdAt: fiveDaysAgo, now })).toEqual({
      text: 'Never used in 30 days',
      tone: 'amber',
    });
    expect(formatSkillUsageTableCell({ count: 0, createdAt: twoHoursAgo, now })).toEqual({
      text: 'New',
      tone: 'muted',
    });
    expect(formatAttachedAgentUses(null)).toBeNull();
    expect(formatAttachedAgentUses(0)).toBe('0 uses');
    expect(formatAttachedAgentUses(1)).toBe('1 use');
    expect(formatAttachedAgentUses(14)).toBe('14 uses');
  });
});
