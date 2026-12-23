import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { OrganizationService } from "@switch-console/switch-client/contracts/workspace";
import type { ConnectorApp } from "@switch-console/switch-client/contracts/connectors";
import { app } from "../../connector-apps/testFixtures";
import OrganizationConnectorsSettings from "./OrganizationConnectorsSettings";

function service(overrides: Partial<OrganizationService> = {}): OrganizationService {
  return {
    slug: "github",
    name: "GitHub",
    category: "Source control",
    description: "Clone, branch, push and open pull requests.",
    setting: null,
    updated_by_name: null,
    updated_at: null,
    server_switched_off: null,
    workspaces_on: 2,
    workspaces_set_own: 0,
    connected_members: 4,
    ...overrides,
  };
}

interface Call {
  method: string;
  path: string;
  body: unknown;
}

/** Answers each `METHOD /path` from `routes`, and records every call. */
function answer(routes: Record<string, unknown>): Call[] {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^\/gateway/, "").split("?")[0];
      const method = init?.method ?? "GET";
      calls.push({ method, path, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      const key = `${method} ${path}`;
      if (!(key in routes))
        return new Response(JSON.stringify({ detail: `unmocked ${key}` }), { status: 404 });
      return new Response(JSON.stringify(routes[key]), { status: 200 });
    }),
  );
  return calls;
}

function lists(services: OrganizationService[], apps: ConnectorApp[]) {
  return {
    "GET /organizations/current": { id: "o1", slug: "acme", name: "Acme Inc", role: "org_admin" },
    "GET /organizations/current/services": { workspaces: 3, services },
    "GET /organizations/current/connector-apps": { public_url: "https://switch.example.test", apps },
  };
}

function Where() {
  const location = useLocation();
  return <output data-testid="where">{`${location.pathname}${location.search}`}</output>;
}

function renderAt(path = "/settings/org/connectors") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route
          path="/settings/org/connectors"
          element={
            <>
              <OrganizationConnectorsSettings />
              <Where />
            </>
          }
        />
        <Route path="/connectors/:connectorId" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("Organization settings › Connectors", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("shows each connector with how far the organization's setting reaches", async () => {
    answer(
      lists(
        [
          service({
            setting: { enabled: true, locked: false },
            workspaces_set_own: 1,
            updated_by_name: "Ada",
            updated_at: "2026-11-03T10:00:00Z",
          }),
        ],
        [],
      ),
    );
    renderAt();

    expect(await screen.findByText("GitHub")).toBeTruthy();
    expect(screen.getByText("On by default")).toBeTruthy();
    expect(screen.getByText(/On in 2 of 3 workspaces · 1 sets its own · 4 people connected · set by Ada/)).toBeTruthy();
    expect(screen.getByRole("switch", { name: "GitHub available in Acme Inc" })).toHaveProperty(
      "checked",
      true,
    );
  });

  it("offers a Google product's setup through the app Google Workspace owns", async () => {
    answer(
      lists(
        [service({ slug: "google-docs", name: "Google Docs", app_slug: "google-workspace" })],
        [app({ source: "none", saved_client_id: null, server_app: false, created_at: null })],
      ),
    );
    renderAt();

    fireEvent.click(await screen.findByRole("button", { name: "Set up org account" }));

    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe(
        "/settings/org/connectors?tab=apps&app=google-workspace",
      ),
    );
  });

  it("says a replaced connector's setting reaches only its own connections", async () => {
    answer(
      lists(
        [
          service({ slug: "google-workspace", name: "Google Workspace", replaced_by: ["google-sheets"] }),
          service({ slug: "google-sheets", name: "Google Sheets" }),
        ],
        [],
      ),
    );
    renderAt();

    expect(
      await screen.findByText(
        "Turning this off affects only people already connected to Google Workspace. Turn Google Sheets on or off separately.",
      ),
    ).toBeTruthy();
  });

  it("asks before turning a connector off everywhere, then locks it off", async () => {
    const calls = answer({
      ...lists([service()], []),
      "PUT /organizations/current/services/github": { warning: null },
    });
    renderAt();

    fireEvent.click(await screen.findByRole("switch", { name: "GitHub available in Acme Inc" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Turn GitHub off in every workspace?")).toBeTruthy();
    expect(calls.some((c) => c.method === "PUT")).toBe(false);
    fireEvent.click(within(dialog).getByRole("button", { name: "Turn off everywhere" }));

    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "PUT",
        path: "/organizations/current/services/github",
        body: { enabled: false, locked: true },
      }),
    );
  });

  it("turns a connector back on by handing the choice to each workspace", async () => {
    const calls = answer({
      ...lists([service({ setting: { enabled: false, locked: true } })], []),
      "DELETE /organizations/current/services/github": { warning: null },
    });
    renderAt();

    fireEvent.click(await screen.findByRole("switch", { name: "GitHub available in Acme Inc" }));

    await waitFor(() =>
      expect(calls.map((c) => `${c.method} ${c.path}`)).toContain(
        "DELETE /organizations/current/services/github",
      ),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(await screen.findByText("Each workspace now decides whether to use GitHub.")).toBeTruthy();
  });

  it("sets the other settings from the menu beside the switch", async () => {
    const calls = answer({
      ...lists([service()], []),
      "PUT /organizations/current/services/github": { warning: "Sibling could not be reached." },
    });
    renderAt();

    fireEvent.click(await screen.findByRole("button", { name: "More settings for GitHub" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: /On in every workspace/ }));

    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "PUT",
        path: "/organizations/current/services/github",
        body: { enabled: true, locked: true },
      }),
    );
    expect(await screen.findByText("Sibling could not be reached.")).toBeTruthy();
  });

  it("offers the organization's app in place of a switch that couldn't take effect", async () => {
    answer(
      lists(
        [service({ slug: "google-workspace", name: "Google Workspace" })],
        [app({ source: "none", saved_client_id: null, server_app: false, created_at: null })],
      ),
    );
    renderAt();

    fireEvent.click(await screen.findByRole("button", { name: "Set up org account" }));

    expect(screen.queryByRole("switch")).toBeNull();
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe(
        "/settings/org/connectors?tab=apps&app=google-workspace",
      ),
    );
    // Today's setup wizard, opened for that app.
    expect(await screen.findByRole("dialog")).toBeTruthy();
  });

  it("offers no set-up anywhere while the server has no public address, and says why", async () => {
    answer({
      ...lists(
        [service({ slug: "google-workspace", name: "Google Workspace" })],
        [app({ source: "none", saved_client_id: null, server_app: false, created_at: null, needs_public_url: true })],
      ),
      "GET /organizations/current/connector-apps": {
        public_url: null,
        apps: [app({ source: "none", saved_client_id: null, server_app: false, created_at: null, needs_public_url: true })],
      },
    });
    renderAt();

    fireEvent.click(await screen.findByRole("button", { name: "Set up org account" }));

    // The app's panel opens in place of the wizard, beside the reason.
    expect(await screen.findByRole("region", { name: "Google Workspace app" })).toBeTruthy();
    expect(screen.getByText(/Set GATEWAY_PUBLIC_URL first/)).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Set up Google Workspace" })).toBeNull();
    const row = screen.getByTestId("app-row-google-workspace");
    expect(within(row).queryByRole("button", { name: /Set up/ })).toBeNull();
  });

  it("keeps the switch where Switch's own app serves the workspaces", async () => {
    answer(
      lists(
        [service({ slug: "google-workspace", name: "Google Workspace" })],
        [app({ source: "none", saved_client_id: null, server_app: true, created_at: null })],
      ),
    );
    renderAt();

    expect(
      await screen.findByRole("switch", { name: "Google Workspace available in Acme Inc" }),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Set up org account" })).toBeNull();
  });

  it("opens a connector's page, with the way back here", async () => {
    answer(lists([service()], []));
    renderAt();

    fireEvent.click(await screen.findByText("GitHub"));

    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/connectors/github"));
  });

  it("lists the apps with who set them up, and opens one in the panel", async () => {
    answer(lists([], [app()]));
    renderAt("/settings/org/connectors?tab=apps");

    const group = await screen.findByRole("region", { name: "Your organization's apps" });
    const row = within(group).getByTestId("app-row-google-workspace");
    expect(within(row).getByText("Set up 2026-10-01 · changed by Ada, 2026-10-15")).toBeTruthy();
    fireEvent.click(within(row).getByRole("button", { name: "Manage Google Workspace" }));

    const panel = await screen.findByRole("region", { name: "Google Workspace app" });
    expect(within(panel).getByText("example-client-id")).toBeTruthy();
    expect(screen.getByTestId("where").textContent).toContain("app=google-workspace");
  });

  it("groups an app on Switch's app, offers the organization's own, and opens either in a side panel", async () => {
    answer(
      lists([], [app({ source: "none", saved_client_id: null, server_app: true, created_at: null })]),
    );
    renderAt("/settings/org/connectors?tab=apps");

    const group = await screen.findByRole("region", { name: "Using Switch's app" });
    const row = within(group).getByTestId("app-row-google-workspace");
    expect(screen.queryByRole("region", { name: "Not set up" })).toBeNull();

    fireEvent.click(within(row).getByRole("button", { name: "Use your own app for Google Workspace" }));
    const setup = await screen.findByRole("region", { name: "App setup" });
    expect(within(setup).getByText("Set up Google Workspace")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Google Workspace app" })).toBeNull();
    fireEvent.click(within(setup).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "App setup" })).toBeNull());

    fireEvent.click(within(row).getByText("Google Workspace"));
    expect(await screen.findByRole("region", { name: "Google Workspace app" })).toBeTruthy();
  });

  it("lists an app nobody set up under Not set up, with Set up", async () => {
    answer(
      lists([], [app({ source: "none", saved_client_id: null, server_app: false, created_at: null })]),
    );
    renderAt("/settings/org/connectors?tab=apps");

    const group = await screen.findByRole("region", { name: "Not set up" });
    const row = within(group).getByTestId("app-row-google-workspace");
    expect(within(row).getByRole("button", { name: "Set up Google Workspace" })).toBeTruthy();
    fireEvent.click(within(row).getByRole("button", { name: "Open Google Workspace" }));
    expect(await screen.findByRole("region", { name: "Google Workspace app" })).toBeTruthy();
  });

  it("opens GitHub's panel with how saving the App GitHub made went", async () => {
    const github = app({
      slug: "github",
      name: "GitHub",
      kind: "github_app",
      source: "none",
      saved_client_id: null,
      server_app: false,
      created_at: null,
    });
    window.sessionStorage.setItem(
      "switch.github-app-manifest",
      JSON.stringify({ state: "example-state", scope: "organization", service: "github", organization: null, startedAt: Date.now() }),
    );
    window.history.replaceState(null, "", "/settings/org/connectors?tab=apps&code=example-code&state=example-state");
    answer({
      ...lists([], [github]),
      "POST /organizations/current/connector-apps/github/manifest/conversion": {
        ...github,
        checks: [],
        created: { name: "Switch (example)", owner: "example-org", html_url: "https://github.com/apps/example" },
      },
    });
    renderAt("/settings/org/connectors?tab=apps");

    const panel = within(await screen.findByRole("region", { name: "GitHub app" }));
    expect(await panel.findByText("GitHub is set up")).toBeTruthy();
    expect(panel.getByText(/Switch \(example\) was created on example-org and saved/)).toBeTruthy();
    expect(screen.getByTestId("where").textContent).toContain("app=github");
    fireEvent.click(panel.getByRole("button", { name: "Close GitHub" }));
    await waitFor(() => expect(screen.queryByText("GitHub is set up")).toBeNull());
  });

  it("counts what removing an app touches before it goes", async () => {
    answer(lists([], [app({ server_app: true })]));
    renderAt("/settings/org/connectors?tab=apps&app=google-workspace");

    const panel = await screen.findByRole("region", { name: "Google Workspace app" });
    fireEvent.click(within(panel).getByRole("button", { name: "More for Google Workspace" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Remove" }));

    const dialog = await screen.findByRole("dialog", { name: /Remove the Google Workspace app/ });
    expect(within(dialog).getByText("Your workspaces go back to Switch's Google Workspace app.")).toBeTruthy();
    expect(within(dialog).getByText("3 workspaces move to Switch's app.")).toBeTruthy();
    expect(within(dialog).getByText("12 connected accounts must reconnect before they work again.")).toBeTruthy();
    expect(
      within(dialog).getByText(
        "5 agent grants stop working until their owners reconnect. The grants themselves are kept.",
      ),
    ).toBeTruthy();
  });
});
