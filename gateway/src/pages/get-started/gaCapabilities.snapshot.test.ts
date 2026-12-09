import { describe, expect, it } from "vitest";
import {
  type Controller,
  type ProviderInfo,
  providerAutoModeUnreviewed,
  providerHasAutoMode,
} from "../../data/management";
import { loginOffered } from "../ai-providers/DeviceProviders";
import { CLOUD_DEVICE_PROVIDERS } from "./onboarding";
import { readyProviderOf } from "./readyProvider";

/**
 * What the web offers for the five GA providers, as it was before the
 * per-provider lists became capability fields the server serves. The
 * expected values are the old ones: the refactor must leave each as it was.
 */

const GA = ["claude", "codex", "opencode", "antigravity", "cursor"];
const PROVIDERS = [
  { id: "claude", label: "Claude Code" },
  { id: "codex", label: "Codex" },
  { id: "opencode", label: "OpenCode" },
  { id: "antigravity", label: "Antigravity" },
  { id: "cursor", label: "Cursor CLI" },
] as ProviderInfo[];

function cloudDevice(signedIn: string[]): Controller {
  return {
    id: "c1",
    status: {
      providers: signedIn.map((provider) => ({ provider, installed: true, auth: "ok" })),
    },
  } as unknown as Controller;
}

describe("the GA five, as before provider capabilities became data", () => {
  it("the same providers can be picked on Switch Cloud before the device reports", () => {
    expect([...CLOUD_DEVICE_PROVIDERS].sort()).toEqual(["antigravity", "claude", "codex", "cursor", "opencode"]);
  });

  it("offers the same signed-in provider first on a Switch Cloud device", () => {
    const first = (signedIn: string[]) =>
      readyProviderOf({ hasDevice: true, controller: cloudDevice(signedIn), providers: PROVIDERS }, [])
        .provider?.id;
    expect(first(GA)).toBe("claude");
    expect(first(["cursor", "antigravity", "opencode", "codex"])).toBe("codex");
    expect(first(["cursor", "antigravity", "opencode"])).toBe("opencode");
    expect(first(["antigravity", "cursor"])).toBe("cursor");
  });

  it("the same providers run in auto mode, and the same one's auto mode reviews nothing", () => {
    const info = (id: string) => PROVIDERS.find((each) => each.id === id)!;
    expect(GA.filter((id) => providerHasAutoMode(info(id).id))).toEqual(["claude", "codex", "opencode", "antigravity"]);
    expect(GA.filter((id) => providerAutoModeUnreviewed(info(id).id))).toEqual(["opencode"]);
  });

  it("can give the same providers a login, on a device and on Switch Cloud", () => {
    expect(GA.filter((id) => loginOffered(id, false))).toEqual(GA);
    expect(GA.filter((id) => loginOffered(id, true))).toEqual(GA);
  });
});
