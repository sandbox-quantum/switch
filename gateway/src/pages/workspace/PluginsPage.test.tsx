import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Plugin } from "@switch-console/switch-client/contracts/plugins";
import { answer, signedInAs } from "../../test/signedIn";
import PluginsPage from "./PluginsPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

function makePlugin(overrides: Partial<Plugin> = {}): Plugin {
  return {
    pluginId: "p1",
    slug: "playground",
    name: "Design playground",
    description: "Design web pages live.",
    store: null,
    urls: ["https://switch.example.com/playground/", "http://localhost:5174/"],
    roomKinds: [],
    actions: [],
    agents: [],
    settings: {},
    declared: false,
    hosted: false,
    liveVersion: null,
    previewUrlTemplate: null,
    createdAt: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("PluginsPage", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("renders http and https screen URLs as links", async () => {
    signedInAs("admin");
    answer({
      "GET /plugins/drafts": [200, { drafts: [] }],
      "GET /plugins": [200, { plugins: [makePlugin()] }],
    });
    render(<PluginsPage />);

    const httpsLink = await screen.findByRole("link", { name: "https://switch.example.com/playground/" });
    expect(httpsLink.getAttribute("href")).toBe("https://switch.example.com/playground/");
    const httpLink = screen.getByRole("link", { name: "http://localhost:5174/" });
    expect(httpLink.getAttribute("href")).toBe("http://localhost:5174/");
  });

  it("does not render non-http(s) screen URLs as links", async () => {
    signedInAs("admin");
    answer({
      "GET /plugins/drafts": [200, { drafts: [] }],
      "GET /plugins": [
        200,
        {
          plugins: [
            makePlugin({
              urls: [
                "javascript:alert(document.domain)",
                "data:text/html,<script>alert(1)</script>",
                "https://switch.example.com/playground/",
              ],
            }),
          ],
        },
      ],
    });
    render(<PluginsPage />);

    expect(await screen.findByText("javascript:alert(document.domain)")).toBeTruthy();
    expect(screen.getByText("data:text/html,<script>alert(1)</script>")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "javascript:alert(document.domain)" })).toBeNull();
    expect(screen.queryByRole("link", { name: "data:text/html,<script>alert(1)</script>" })).toBeNull();
    const safeLink = screen.getByRole("link", { name: "https://switch.example.com/playground/" });
    expect(safeLink.getAttribute("href")).toBe("https://switch.example.com/playground/");
  });
});
