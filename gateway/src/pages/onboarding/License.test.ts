import { describe, expect, it } from "vitest";
import { reflowLicense } from "./License";

describe("reflowLicense", () => {
  it("joins lines broken only to wrap them, and keeps short lines, centred titles and paragraphs", () => {
    const text = [
      "Software: Agent Switch",
      "Copyright (c) 2026 Somebody",
      "",
      "This software is licensed to you under the Apache 2.0 License as limited by",
      "the condition below.",
      "",
      "                                 Apache License",
      "                           Version 2.0, January 2004",
      "",
      "   1. Definitions. This paragraph is indented and wrapped at the column, as",
      "      its continuation lines are.",
    ].join("\n");
    expect(reflowLicense(text)).toBe(
      [
        "Software: Agent Switch",
        "Copyright (c) 2026 Somebody",
        "",
        "This software is licensed to you under the Apache 2.0 License as limited by the condition below.",
        "",
        "                                 Apache License",
        "                           Version 2.0, January 2004",
        "",
        "   1. Definitions. This paragraph is indented and wrapped at the column, as its continuation lines are.",
      ].join("\n"),
    );
  });
});
