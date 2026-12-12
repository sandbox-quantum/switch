import { describe, expect, it } from "vitest";
import {
  formatAgentChipUses,
  formatAgentSkillUsage,
  formatSkillDetailUsage,
  formatUsageCount,
  formatWebTableUsage,
} from "./skillUsageFormat";

describe("skillUsageFormat", () => {
  const now = new Date(2026, 11, 12, 15, 30, 0);
  const oldCreated = new Date(2026, 11, 1, 10, 0, 0).toISOString();
  const newCreated = new Date(2026, 11, 12, 13, 0, 0).toISOString();
  const todayAt0912 = new Date(2026, 11, 12, 9, 12, 0).toISOString();
  const yesterday = new Date(2026, 11, 11, 18, 0, 0).toISOString();
  const dec4 = new Date(2026, 11, 4, 8, 0, 0).toISOString();
  const recentCountedSince = new Date(2026, 11, 10, 0, 0, 0).toISOString();
  const oldCountedSince = new Date(2026, 10, 1, 0, 0, 0).toISOString();

  it("formats table cells, detail lines, and agent rows with counted-since and untracked guards", () => {
    expect(formatUsageCount(999_950)).toBe("1M");
    expect(formatUsageCount(1_240_000)).toBe("1.2M");
    expect(formatWebTableUsage(0, null, newCreated, now, recentCountedSince)).toEqual({
      text: "New",
      tone: "muted",
    });
    expect(formatWebTableUsage(0, null, oldCreated, now, recentCountedSince)).toEqual({
      text: "No uses since 10 Dec",
      tone: "muted",
    });
    expect(formatWebTableUsage(0, null, oldCreated, now, oldCountedSince)).toEqual({
      text: "Never used",
      tone: "amber",
    });
    expect(formatWebTableUsage(0, null, oldCreated, now, oldCountedSince, true)).toEqual({
      text: "Not tracked",
      title: "Usage not tracked for some agents",
      tone: "muted",
    });
    expect(formatSkillDetailUsage(0, null, oldCreated, now, recentCountedSince, true)).toEqual({
      text: "Usage not tracked for some agents",
      tone: "muted",
    });
    expect(formatWebTableUsage(14, todayAt0912, oldCreated, now)).toEqual({
      text: "14 · last used today",
      tone: "default",
    });
    expect(formatWebTableUsage(1200, yesterday, oldCreated, now)).toEqual({
      text: "1.2k · last used yesterday",
      tone: "default",
    });
    expect(formatSkillDetailUsage(1, dec4, oldCreated, now)).toEqual({
      text: "Used once in 30 days · last used 4 Dec",
      tone: "muted",
    });
    expect(formatSkillDetailUsage(0, null, oldCreated, now, recentCountedSince)).toEqual({
      text: "No uses since 10 Dec",
      tone: "muted",
    });
    expect(formatAgentChipUses(0, false)).toBe("Usage not tracked for this agent");
    expect(formatAgentChipUses(1)).toBe("1 use");
    expect(formatAgentChipUses(7)).toBe("7 uses");
    expect(
      formatAgentSkillUsage(0, null, dec4, oldCreated, "codex-bot", now, oldCountedSince, false),
    ).toEqual({
      text: "Usage not tracked for this agent",
      tone: "muted",
    });
    expect(formatAgentSkillUsage(0, null, todayAt0912, oldCreated, "reviewer", now)).toEqual({
      text: "New · attached today at 09:12",
      tone: "muted",
    });
    expect(
      formatAgentSkillUsage(0, null, dec4, oldCreated, "reviewer", now, recentCountedSince, true),
    ).toEqual({
      text: "No uses since 10 Dec",
      tone: "muted",
    });
    expect(
      formatAgentSkillUsage(0, null, dec4, oldCreated, "reviewer", now, oldCountedSince, true),
    ).toEqual({
      text: "Never used by reviewer in 30 days",
      tone: "amber",
    });
    expect(formatAgentSkillUsage(3, yesterday, dec4, oldCreated, "reviewer", now)).toEqual({
      text: "Used 3 times by reviewer in 30 days · last used yesterday",
      tone: "muted",
    });
  });
});
