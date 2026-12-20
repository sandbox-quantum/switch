import { describe, expect, it } from "vitest";
import type { ProviderStatus } from "@switch-console/switch-client/contracts/management";
import { providerReport } from "../ai-providers/DeviceProviders";
import { providerProblem } from "./deviceHealth";

function report(extra: Partial<ProviderStatus>): ProviderStatus {
  return {
    provider: "copilot",
    installed: true,
    version: "1.0.124",
    auth: "ok",
    auth_source: "local",
    checked_at: "2026-12-09T12:00:00Z",
    ...extra,
  };
}

describe("a provider's sign-in, in a few words", () => {
  it("says a login the device could not confirm is not confirmed, and not ready", () => {
    const unconfirmed = report({ auth: "unconfirmed", auth_source: null });
    expect(providerProblem(unconfirmed)).toBe("sign-in not confirmed");
    expect(providerReport(unconfirmed)).toEqual({
      provider: "copilot",
      ready: false,
      problem: "sign-in not confirmed",
    });
  });

  it("names every other state as before", () => {
    expect(providerProblem(report({}))).toBeNull();
    expect(providerProblem(report({ auth: "missing" }))).toBe("sign-in missing");
    expect(providerProblem(report({ auth: "unknown" }))).toBe("sign-in unknown");
    expect(providerProblem(report({ installed: false, auth: "unknown" }))).toBeNull();
  });
});
