import { describe, expect, it } from "vitest";
import { buddyStart } from "./PendingBuddy";

describe("buddyStart", () => {
  it("starts with the provider already signed in on the person's device", () => {
    expect(buddyStart({ state: "ready", provider: { id: "codex", label: "Codex" } })).toEqual({
      label: "Start switch-buddy with Codex",
      to: "/get-started?from=pending&start=codex",
    });
  });

  it.each(["none", "unknown", "loading"] as const)("goes to Get started to choose one when %s", (state) => {
    expect(buddyStart({ state, provider: null })).toEqual({ label: "Set up switch-buddy", to: "/get-started?from=pending" });
  });
});
