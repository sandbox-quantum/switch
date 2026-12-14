/**
 * Shared formatting helpers for 30-day Library skill load analytics.
 *
 * Used by both Switch Console and the web dashboard so card footers,
 * skill detail headings, attached-agent chips, agent skill panels, and the
 * web Skills table stay 100% consistent.
 */

import { differenceInCalendarDays, format } from 'date-fns';

export type SkillUsageTone = 'default' | 'amber' | 'muted';

export type SkillUsageLabel = {
  text: string;
  tone: SkillUsageTone;
};

const MS_PER_DAY = 24 * 60 * 60 * 1000;

function parseDate(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const parsed = new Date(iso);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

export function formatCompactUsageCount(count: number): string {
  const safe = Math.max(0, Math.floor(count));
  if (safe < 1000) return String(safe);
  // Avoid "1000k" for 999,950..999,999 by promoting to M at the rounding boundary.
  if (safe < 999_950) {
    const k = (safe / 1000).toFixed(1).replace(/\.0$/, '');
    return `${k}k`;
  }
  const m = (safe / 1_000_000).toFixed(1).replace(/\.0$/, '');
  return `${m}M`;
}

export function isWithin24Hours(iso: string | null | undefined, now: Date = new Date()): boolean {
  const dt = parseDate(iso);
  if (!dt) return false;
  const ageMs = now.getTime() - dt.getTime();
  return ageMs >= -60_000 && ageMs < MS_PER_DAY;
}

export function formatRelativeUsageTime(
  iso: string | null | undefined,
  now: Date = new Date(),
  options?: { includeTimeToday?: boolean }
): string | null {
  const dt = parseDate(iso);
  if (!dt) return null;
  const days = differenceInCalendarDays(now, dt);
  if (days <= 0) {
    if (options?.includeTimeToday === false) return 'today';
    return `today at ${format(dt, 'HH:mm')}`;
  }
  if (days === 1) {
    return 'yesterday';
  }
  return format(dt, 'd MMM');
}

export function formatAttachedAgentUses(count: number | null | undefined): string | null {
  if (count == null) return null;
  const safe = Math.max(0, Math.floor(count));
  return safe === 1 ? '1 use' : `${formatCompactUsageCount(safe)} uses`;
}

export function formatSkillUsageSummary(input: {
  count: number | null | undefined;
  lastUsedAt?: string | null;
  createdAt?: string | null;
  attachedAgentsCount?: number;
  hasTrackedAgents?: boolean | null;
  now?: Date;
  separator?: 'dot' | 'comma';
}): SkillUsageLabel | null {
  if (input.count == null) return null;
  const now = input.now ?? new Date();
  const count = Math.max(0, Math.floor(input.count));
  if (count === 0) {
    if ((input.attachedAgentsCount ?? 0) > 0 && input.hasTrackedAgents === false) {
      return null;
    }
    if (isWithin24Hours(input.createdAt, now)) {
      return { text: 'New', tone: 'muted' };
    }
    return { text: 'Never used in 30 days', tone: 'amber' };
  }
  const rel = formatRelativeUsageTime(input.lastUsedAt, now);
  const joiner = input.separator === 'comma' ? ', ' : ' · ';
  if (count === 1) {
    return {
      text: rel ? `Used once in 30 days${joiner}last used ${rel}` : 'Used once in 30 days',
      tone: 'default',
    };
  }
  const compact = formatCompactUsageCount(count);
  return {
    text: rel
      ? `Used ${compact} times in 30 days${joiner}last used ${rel}`
      : `Used ${compact} times in 30 days`,
    tone: 'default',
  };
}

export function formatAgentSkillUsage(input: {
  count: number | null | undefined;
  agentName: string;
  lastUsedAt?: string | null;
  attachedAt?: string | null;
  usageTracked?: boolean | null;
  now?: Date;
}): SkillUsageLabel | null {
  if (input.usageTracked === false || input.count == null) return null;
  const now = input.now ?? new Date();
  const count = Math.max(0, Math.floor(input.count));
  if (count === 0) {
    if (!input.attachedAt) return null;
    if (isWithin24Hours(input.attachedAt, now)) {
      const rel = formatRelativeUsageTime(input.attachedAt, now);
      return {
        text: rel ? `New · attached ${rel}` : 'New',
        tone: 'muted',
      };
    }
    return {
      text: `Never used by ${input.agentName} in 30 days`,
      tone: 'amber',
    };
  }
  const rel = formatRelativeUsageTime(input.lastUsedAt, now);
  if (count === 1) {
    return {
      text: rel
        ? `Used once by ${input.agentName} in 30 days · last ${rel}`
        : `Used once by ${input.agentName} in 30 days`,
      tone: 'default',
    };
  }
  const compact = formatCompactUsageCount(count);
  return {
    text: rel
      ? `Used ${compact} times by ${input.agentName} in 30 days · last ${rel}`
      : `Used ${compact} times by ${input.agentName} in 30 days`,
    tone: 'default',
  };
}

export function formatSkillUsageTableCell(input: {
  count: number | null | undefined;
  lastUsedAt?: string | null;
  createdAt?: string | null;
  attachedAgentsCount?: number;
  hasTrackedAgents?: boolean | null;
  now?: Date;
}): SkillUsageLabel | null {
  if (input.count == null) return null;
  const now = input.now ?? new Date();
  const count = Math.max(0, Math.floor(input.count));
  if (count === 0) {
    if ((input.attachedAgentsCount ?? 0) > 0 && input.hasTrackedAgents === false) {
      return null;
    }
    if (isWithin24Hours(input.createdAt, now)) {
      return { text: 'New', tone: 'muted' };
    }
    return { text: 'Never used in 30 days', tone: 'amber' };
  }
  const compact = formatCompactUsageCount(count);
  const rel = formatRelativeUsageTime(input.lastUsedAt, now, { includeTimeToday: false });
  return {
    text: rel ? `${compact} · last ${rel}` : compact,
    tone: 'default',
  };
}
