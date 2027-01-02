import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { App, AppDraft } from "@switch-console/switch-client/contracts/apps";
import { answer, signedInAs } from "../../test/signedIn";
import AppPage from "./AppPage";
import AppsPage from "./AppsPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

function makeApp(overrides: Partial<App> = {}): App {
  return {
    appId: "p1",
    slug: "playground",
    name: "Design playground",
    description: "Design web pages live.",
    store: null,
    urls: ["https://switch.example.com/playground/"],
    roomKinds: [],
    actions: [],
    agents: [{ key: "designer", description: "Builds the pages", instructions: "" }],
    settings: {},
    hosted: false,
    liveVersion: null,
    previewUrlTemplate: null,
    about: { howItWorks: ["Describe the page you want", "An agent builds it"], color: "pink", cover: null },
    setup: [],
    needsSetup: 0,
    madeBy: null,
    canManage: false,
    official: false,
    officialSlug: null,
    officialPinnedVersion: null,
    visibility: "workspace",
    disabledByOperator: false,
    createdAt: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

const DRAFT: AppDraft = {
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
      "GET /apps/drafts": [200, { drafts: [DRAFT] }],
      "GET /apps": [200, { apps: [makeApp()] }],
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
      "GET /apps/drafts": [200, { drafts: [] }],
      "GET /apps": [200, { apps: [makeApp({ hosted: true, liveVersion: 3 })] }],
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

  it("gives its maker the versions and lets a workspace admin make one live", async () => {
    signedInAs("admin");
    answer({
      "GET /apps/drafts": [200, { drafts: [DRAFT] }],
      "GET /apps": [200, { apps: [] }],
      "GET /apps/release-notes/versions": [200, { versions: [DRAFT.latest], liveVersion: null }],
    });
    renderAt("/apps/release-notes?tab=versions");

    expect(await screen.findByRole("button", { name: "Upload a version" })).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Delete" })).toBeTruthy();
    expect(screen.getAllByRole("button", { name: "Make live" }).length).toBeGreaterThan(0);
  });

  it("splits official apps and workspace apps and labels Apps as Beta", async () => {
    signedInAs("member");
    answer({
      "GET /apps/drafts": [200, { drafts: [] }],
      "GET /apps": [
        200,
        {
          apps: [
            makeApp({ slug: "designs", name: "Design Playground", official: true, officialSlug: "designs" }),
            makeApp({ slug: "custom-app", name: "Custom App", official: false }),
          ],
        },
      ],
    });
    renderAt("/apps");

    expect(await screen.findByText("Official apps")).toBeTruthy();
    expect(screen.getByText("Workspace apps")).toBeTruthy();
    expect(screen.getByRole("button", { name: "About Apps Beta" })).toBeTruthy();
  });

  it("does not open an address that is not http or https", async () => {
    signedInAs("admin");
    answer({
      "GET /apps/drafts": [200, { drafts: [] }],
      "GET /apps": [200, { apps: [makeApp({ urls: ["javascript:alert(document.domain)"], canManage: true })] }],
    });
    renderAt("/apps/playground?tab=advanced");

    expect(await screen.findByText("javascript:alert(document.domain)")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "javascript:alert(document.domain)" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Open app" })).toBeNull();
  });
});
