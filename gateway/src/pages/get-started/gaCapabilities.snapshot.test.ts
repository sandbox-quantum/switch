import registered from "../../../../console/packages/agent-providers/src/providers/support.json";
import { describe, expect, it } from "vitest";
import { providerAutoModeUnreviewed, providerHasAutoMode, providerSupport } from "../../data/management";
import type { Controller, ProviderInfo } from "@switch-console/switch-client/contracts/management";
import { loginOffered } from "../ai-providers/DeviceProviders";
import { readyProviderOf } from "./readyProvider";

/**
 * What the web offers for the five GA providers, as it was before the
 * per-provider lists became capability fields the server serves. The
 * expected values are the old ones: the refactor must leave each as it was.
 */

const GA = ["claude", "codex", "opencode", "antigravity", "cursor"];
// The GA five as the server serves them: their support as both registries
// hold it (support.json), and auto mode as core's provider table has it.
const PROVIDERS = [
  { id: "claude", label: "Claude Code", supports_auto_mode: true, new_agent_auto_mode: true },
  { id: "codex", label: "Codex", supports_auto_mode: true, new_agent_auto_mode: true },
  { id: "opencode", label: "OpenCode", supports_auto_mode: true, new_agent_auto_mode: false },
  { id: "antigravity", label: "Antigravity", supports_auto_mode: true, new_agent_auto_mode: true },
  { id: "cursor", label: "Cursor CLI", supports_auto_mode: false, new_agent_auto_mode: true },
].map((each) => ({
  ...registered[each.id as keyof typeof registered],
  ...each,
  advanced_fields: [],
})) as ProviderInfo[];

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
    const onEveryCloudDevice = GA.filter((id) => providerSupport(PROVIDERS, id).cloud !== null);
    expect(onEveryCloudDevice.sort()).toEqual(["antigravity", "claude", "codex", "cursor", "opencode"]);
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
    expect(GA.filter((id) => providerHasAutoMode(info(id)))).toEqual(["claude", "codex", "opencode", "antigravity"]);
    expect(GA.filter((id) => providerAutoModeUnreviewed(info(id)))).toEqual(["opencode"]);
  });

  it("can give the same providers a login, on a device and on Switch Cloud", () => {
    expect(GA.filter((id) => loginOffered(providerSupport(PROVIDERS, id), false))).toEqual(GA);
    expect(GA.filter((id) => loginOffered(providerSupport(PROVIDERS, id), true))).toEqual(GA);
  });
});
