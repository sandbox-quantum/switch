/**
 * Shared formatting helpers for 30-day Library skill load analytics.
 *
 * Used by both Switch Console and the web dashboard so card footers,
 * skill detail headings, attached-agent chips, agent skill panels, and the
 * web Skills table stay 100% consistent.
 */

export type SkillUsageTone = 'default' | 'amber' | 'muted';

export type SkillUsageLabel = {
  text: string;
  tone: SkillUsageTone;
};

const MS_PER_DAY = 24 * 60 * 60 * 1000;
const SHORT_MONTHS = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
] as const;

function parseDate(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const parsed = new Date(iso);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

function pad2(n: number): string {
  return n < 10 ? `0${n}` : String(n);
}

function isSameLocalDay(a: Date, b: Date): boolean {
  return (
    a.getFullYear() === b.getFullYear() &&
    a.getMonth() === b.getMonth() &&
    a.getDate() === b.getDate()
  );
}

export function formatCompactUsageCount(count: number): string {
  const safe = Math.max(0, Math.floor(count));
  if (safe < 1000) return String(safe);
  if (safe < 1_000_000) {
    const k = (safe / 1000).toFixed(1).replace(/\.0$/, '');
    return `${k}k`;
  }
  const m = (safe / 1_000_000).toFixed(1).replace(/\.0$/, '');
  return `${m}m`;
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
  if (isSameLocalDay(dt, now)) {
    if (options?.includeTimeToday === false) return 'today';
    return `today at ${pad2(dt.getHours())}:${pad2(dt.getMinutes())}`;
  }
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  if (isSameLocalDay(dt, yesterday)) {
    return 'yesterday';
  }
  return `${dt.getDate()} ${SHORT_MONTHS[dt.getMonth()]}`;
}

export function formatAttachedAgentUses(count: number): string {
  const safe = Math.max(0, Math.floor(count));
  return safe === 1 ? '1 use' : `${formatCompactUsageCount(safe)} uses`;
}

export function formatSkillUsageSummary(input: {
  count: number;
  lastUsedAt?: string | null;
  createdAt?: string | null;
  now?: Date;
}): SkillUsageLabel {
  const now = input.now ?? new Date();
  const count = Math.max(0, Math.floor(input.count));
  if (count === 0) {
    if (isWithin24Hours(input.createdAt, now)) {
      return { text: 'New', tone: 'muted' };
    }
    return { text: 'Never used in 30 days', tone: 'amber' };
  }
  const rel = formatRelativeUsageTime(input.lastUsedAt, now);
  if (count === 1) {
    return {
      text: rel ? `Used once in 30 days · last used ${rel}` : 'Used once in 30 days',
      tone: 'default',
    };
  }
  const compact = formatCompactUsageCount(count);
  return {
    text: rel
      ? `Used ${compact} times in 30 days · last used ${rel}`
      : `Used ${compact} times in 30 days`,
    tone: 'default',
  };
}

export function formatAgentSkillUsage(input: {
  count: number;
  agentName: string;
  lastUsedAt?: string | null;
  attachedAt?: string | null;
  createdAt?: string | null;
  now?: Date;
}): SkillUsageLabel {
  const now = input.now ?? new Date();
  const count = Math.max(0, Math.floor(input.count));
  if (count === 0) {
    const ref = input.attachedAt ?? input.createdAt;
    if (isWithin24Hours(ref, now)) {
      const rel = formatRelativeUsageTime(ref, now);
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
  count: number;
  lastUsedAt?: string | null;
  createdAt?: string | null;
  now?: Date;
}): SkillUsageLabel {
  const now = input.now ?? new Date();
  const count = Math.max(0, Math.floor(input.count));
  if (count === 0) {
    if (isWithin24Hours(input.createdAt, now)) {
      return { text: 'New', tone: 'muted' };
    }
    return { text: 'Never used', tone: 'amber' };
  }
  const compact = formatCompactUsageCount(count);
  const rel = formatRelativeUsageTime(input.lastUsedAt, now, { includeTimeToday: false });
  return {
    text: rel ? `${compact} · last ${rel}` : compact,
    tone: 'default',
  };
}
