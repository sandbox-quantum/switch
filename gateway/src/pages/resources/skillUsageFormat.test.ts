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
  const newCreated = new Date(2026, 11, 12, 12, 0, 0).toISOString();
  const todayAt0912 = new Date(2026, 11, 12, 9, 12, 0).toISOString();
  const yesterday = new Date(2026, 11, 11, 18, 0, 0).toISOString();
  const dec4 = new Date(2026, 11, 4, 8, 0, 0).toISOString();

  it("formats web table usage cells", () => {
    expect(formatWebTableUsage(0, null, newCreated, now)).toEqual({ text: "New", tone: "muted" });
    expect(formatWebTableUsage(0, null, oldCreated, now)).toEqual({
      text: "Never used",
      tone: "amber",
    });
    expect(formatWebTableUsage(14, todayAt0912, oldCreated, now)).toEqual({
      text: "14 · last today",
      tone: "default",
    });
    expect(formatWebTableUsage(1200, dec4, oldCreated, now)).toEqual({
      text: "1.2k · last 4 Dec",
      tone: "default",
    });
  });

  it("formats detail and agent usage copy", () => {
    expect(formatSkillDetailUsage(1, todayAt0912, oldCreated, now)).toEqual({
      text: "Used once in 30 days, last used today at 09:12",
      tone: "muted",
    });
    expect(formatUsageCount(999_950)).toBe("1M");
    expect(formatUsageCount(1_240_000)).toBe("1.2M");
    expect(formatAgentChipUses(1)).toBe("1 use");
    expect(formatAgentChipUses(8)).toBe("8 uses");
    expect(formatAgentSkillUsage(0, null, todayAt0912, oldCreated, "coder", now)).toEqual({
      text: "New · attached today at 09:12",
      tone: "muted",
    });
    expect(formatAgentSkillUsage(2, yesterday, dec4, oldCreated, "coder", now)).toEqual({
      text: "Used 2 times by coder in 30 days · last yesterday",
      tone: "muted",
    });
  });
});
