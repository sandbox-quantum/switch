import { describe, expect, it } from "vitest";
import { pendingBuddyPath } from "./paths";

describe("pendingBuddyPath", () => {
  it("starts with the provider signed in on the person's device", () => {
    expect(pendingBuddyPath("claude")).toBe("/get-started?from=pending&start=claude");
  });

  it("goes to Get started to choose one when none is signed in", () => {
    expect(pendingBuddyPath(null)).toBe("/get-started?from=pending");
  });

  it("escapes a provider id", () => {
    expect(pendingBuddyPath("a b&c")).toBe("/get-started?from=pending&start=a+b%26c");
  });
});
