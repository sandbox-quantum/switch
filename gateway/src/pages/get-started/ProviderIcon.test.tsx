import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { PROVIDER_ICON_IDS, ProviderIcon } from "./ProviderIcon";

// Read through Vite rather than node:fs, which the gateway has no types for.
const pluginIcons = import.meta.glob("../../../../console/packages/plugins/src/agents/impl/*/icon.ts");
const pluginIds = Object.keys(pluginIcons)
  .map((path) => path.split("/").at(-2)!)
  .sort();

afterEach(cleanup);

describe("ProviderIcon", () => {
  it("has an icon for every provider Console's plugins draw one for", () => {
    expect(pluginIds.length).toBeGreaterThan(0);
    const missing = pluginIds.filter((id) => !PROVIDER_ICON_IDS.includes(id));
    expect(missing, `providers with a Console icon but none on the web: ${missing.join(", ")}`).toEqual([]);
  });

  it("draws Muse", () => {
    const { getByRole } = render(<ProviderIcon provider="muse" size={24} />);
    expect(getByRole("img", { name: "Muse Code" })).toBeTruthy();
  });
});
