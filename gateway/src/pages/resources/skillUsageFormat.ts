const SHORT_MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
] as const;

const THIRTY_DAYS_MS = 30 * 24 * 60 * 60 * 1000;

export function formatUsageCount(count: number): string {
  if (count >= 999_950) {
    return `${(count / 1_000_000).toFixed(1).replace(/\.0$/, "")}M`;
  }
  if (count >= 1000) {
    return `${(count / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  }
  return String(count);
}

export function formatShortDate(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return `${date.getDate()} ${SHORT_MONTHS[date.getMonth()]}`;
}

export function isWithinInitialCountingWindow(
  usageCountedSince: string | null | undefined,
  now: Date = new Date(),
): boolean {
  if (!usageCountedSince) return false;
  const started = new Date(usageCountedSince).getTime();
  if (Number.isNaN(started)) return false;
  return now.getTime() - started < THIRTY_DAYS_MS;
}

export function formatRelativeUsedAt(iso: string, now: Date = new Date()): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();
  if (sameDay) {
    const hh = String(date.getHours()).padStart(2, "0");
    const mm = String(date.getMinutes()).padStart(2, "0");
    return `today at ${hh}:${mm}`;
  }
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  const isYesterday =
    date.getFullYear() === yesterday.getFullYear() &&
    date.getMonth() === yesterday.getMonth() &&
    date.getDate() === yesterday.getDate();
  if (isYesterday) {
    return "yesterday";
  }
  return `${date.getDate()} ${SHORT_MONTHS[date.getMonth()]}`;
}

export function formatShortRelativeDay(iso: string, now: Date = new Date()): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();
  if (sameDay) return "today";
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  const isYesterday =
    date.getFullYear() === yesterday.getFullYear() &&
    date.getMonth() === yesterday.getMonth() &&
    date.getDate() === yesterday.getDate();
  if (isYesterday) return "yesterday";
  return `${date.getDate()} ${SHORT_MONTHS[date.getMonth()]}`;
}

export function isNewSkill(createdAt: string, now: Date = new Date()): boolean {
  const created = new Date(createdAt).getTime();
  if (Number.isNaN(created)) return false;
  return now.getTime() - created < 24 * 60 * 60 * 1000;
}

export function formatSkillDetailUsage(
  count: number,
  lastUsedAt: string | null | undefined,
  createdAt: string,
  now: Date = new Date(),
  usageCountedSince?: string | null,
  hasUntrackedAgents?: boolean,
): { text: string; tone: "muted" | "amber" } {
  if (count <= 0) {
    if (hasUntrackedAgents) {
      return { text: "Usage not tracked for some agents", tone: "muted" };
    }
    if (isNewSkill(createdAt, now)) {
      return { text: "New", tone: "muted" };
    }
    if (usageCountedSince && isWithinInitialCountingWindow(usageCountedSince, now)) {
      return { text: `No uses since ${formatShortDate(usageCountedSince)}`, tone: "muted" };
    }
    return { text: "Never used in 30 days", tone: "amber" };
  }
  const head =
    count === 1 ? "Used once in 30 days" : `Used ${formatUsageCount(count)} times in 30 days`;
  if (!lastUsedAt) return { text: head, tone: "muted" };
  return { text: `${head} · last used ${formatRelativeUsedAt(lastUsedAt, now)}`, tone: "muted" };
}

export function formatWebTableUsage(
  count: number,
  lastUsedAt: string | null | undefined,
  createdAt: string,
  now: Date = new Date(),
  usageCountedSince?: string | null,
  hasUntrackedAgents?: boolean,
): { text: string; title?: string; tone: "default" | "muted" | "amber" } {
  if (count <= 0) {
    if (hasUntrackedAgents) {
      return {
        text: "Not tracked",
        title: "Usage not tracked for some agents",
        tone: "muted",
      };
    }
    if (isNewSkill(createdAt, now)) {
      return { text: "New", tone: "muted" };
    }
    if (usageCountedSince && isWithinInitialCountingWindow(usageCountedSince, now)) {
      return { text: `No uses since ${formatShortDate(usageCountedSince)}`, tone: "muted" };
    }
    return { text: "Never used", tone: "amber" };
  }
  const n = formatUsageCount(count);
  if (!lastUsedAt) return { text: n, tone: "default" };
  return { text: `${n} · last used ${formatShortRelativeDay(lastUsedAt, now)}`, tone: "default" };
}

export function formatAgentChipUses(count: number, usageTracked?: boolean | null): string {
  if (usageTracked === false) {
    return "Usage not tracked for this agent";
  }
  return count === 1 ? "1 use" : `${formatUsageCount(count)} uses`;
}

export function formatAgentSkillUsage(
  count: number,
  lastUsedAt: string | null | undefined,
  attachedAt: string | null | undefined,
  createdAt: string,
  agentName: string,
  now: Date = new Date(),
  usageCountedSince?: string | null,
  usageTracked?: boolean | null,
): { text: string; tone: "muted" | "amber" } {
  if (usageTracked === false) {
    return { text: "Usage not tracked for this agent", tone: "muted" };
  }
  if (count <= 0) {
    if (attachedAt && isNewSkill(attachedAt, now)) {
      return {
        text: `New · attached ${formatRelativeUsedAt(attachedAt, now)}`,
        tone: "muted",
      };
    }
    if (!attachedAt && isNewSkill(createdAt, now)) {
      return { text: "New", tone: "muted" };
    }
    if (usageCountedSince && isWithinInitialCountingWindow(usageCountedSince, now)) {
      return { text: `No uses since ${formatShortDate(usageCountedSince)}`, tone: "muted" };
    }
    return { text: `Never used by ${agentName} in 30 days`, tone: "amber" };
  }
  const head =
    count === 1
      ? `Used once by ${agentName} in 30 days`
      : `Used ${formatUsageCount(count)} times by ${agentName} in 30 days`;
  if (!lastUsedAt) return { text: head, tone: "muted" };
  return { text: `${head} · last used ${formatRelativeUsedAt(lastUsedAt, now)}`, tone: "muted" };
}
