import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Plugin, PluginDraft } from "@switch-console/switch-client/contracts/plugins";
import { answer, signedInAs } from "../../test/signedIn";
import AppPage from "./AppPage";
import AppsPage from "./AppsPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

function makePlugin(overrides: Partial<Plugin> = {}): Plugin {
  return {
    pluginId: "p1",
    slug: "playground",
    name: "Design playground",
    description: "Design web pages live.",
    store: null,
    urls: ["https://switch.example.com/playground/"],
    roomKinds: [],
    actions: [],
    agents: [{ key: "designer", description: "Builds the pages", instructions: "" }],
    settings: {},
    declared: false,
    hosted: false,
    liveVersion: null,
    previewUrlTemplate: null,
    about: { howItWorks: ["Describe the page you want", "An agent builds it"], color: "pink", cover: null },
    setup: [],
    needsSetup: 0,
    madeBy: null,
    canManage: false,
    createdAt: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

const DRAFT: PluginDraft = {
  slug: "release-notes",
  name: "Release notes",
  description: null,
  about: { howItWorks: [], color: null, cover: null },
  setup: [],
  needsSetup: 0,
  madeBy: { kind: "user", id: "u1", name: "Ada" },
  versions: 1,
  latest: {
    slug: "release-notes",
    version: 1,
    note: "",
    files: 2,
    bytes: 100,
    publishedBy: { kind: "user", id: "u1", name: "Ada" },
    createdAt: "2026-01-01T00:00:00Z",
    live: false,
    previewUrl: null,
  },
};

function renderAt(path: string) {
  render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/apps" element={<AppsPage />} />
        <Route path="/apps/:slug" element={<AppPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("the Apps pages", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("lists live apps and the person's drafts as cards that open the app", async () => {
    signedInAs("member");
    answer({
      "GET /plugins/drafts": [200, { drafts: [DRAFT] }],
      "GET /plugins": [200, { plugins: [makePlugin()] }],
    });
    renderAt("/apps");

    const live = await screen.findByRole("link", { name: /Design playground/ });
    expect(live.getAttribute("href")).toBe("/apps/playground");
    const draft = screen.getByRole("link", { name: /Release notes/ });
    expect(draft.textContent).toContain("Draft");
    expect(screen.getByRole("link", { name: "New app" }).getAttribute("href")).toBe("/apps/new");
  });

  it("shows someone who does not manage an app its About and no tab to change it", async () => {
    signedInAs("member");
    answer({
      "GET /plugins/drafts": [200, { drafts: [] }],
      "GET /plugins": [200, { plugins: [makePlugin({ hosted: true, liveVersion: 3 })] }],
    });
    renderAt("/apps/playground");

    expect(await screen.findByText("Describe the page you want")).toBeTruthy();
    expect(screen.getByText("Design web pages live.")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Open app" }).getAttribute("href")).toBe(
      "https://switch.example.com/playground/",
    );
    expect(screen.queryByRole("tab", { name: "Versions" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Settings" })).toBeNull();
  });

  it("gives its maker the versions, and leaves making one live to an admin", async () => {
    signedInAs("member");
    answer({
      "GET /plugins/drafts": [200, { drafts: [DRAFT] }],
      "GET /plugins": [200, { plugins: [] }],
      "GET /plugins/release-notes/versions": [200, { versions: [DRAFT.latest], liveVersion: null }],
    });
    renderAt("/apps/release-notes?tab=versions");

    expect(await screen.findByRole("button", { name: "Upload a version" })).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Delete" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Make live" })).toBeNull();
  });

  it("does not open an address that is not http or https", async () => {
    signedInAs("admin");
    answer({
      "GET /plugins/drafts": [200, { drafts: [] }],
      "GET /plugins": [200, { plugins: [makePlugin({ urls: ["javascript:alert(document.domain)"], canManage: true })] }],
    });
    renderAt("/apps/playground?tab=advanced");

    expect(await screen.findByText("javascript:alert(document.domain)")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "javascript:alert(document.domain)" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Open app" })).toBeNull();
  });
});
