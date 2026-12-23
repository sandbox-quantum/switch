import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ServiceAgent,
  ServiceConnection,
  ServiceGrant,
  ServiceInWorkspace,
} from "@switch-console/switch-client/contracts/connectors";
import { useAuth } from "../../data/AuthContext";
import { pastedConnector, serviceConnection } from "../../test/serviceConnection";
import ConnectorPage from "./ConnectorPage";
import { accountChangedIntro } from "./GrantReach";
import { SWITCH_TO_TOKEN_NOTE } from "./PasteDialog";
import { agentListEntry } from "../../test/agentFixtures";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

function signedIn({ admin = false, orgAdmin = false, operator = false, connectorApps = false, inOrganization = false } = {}) {
  vi.mocked(useAuth).mockReturnValue({
    session: {
      user: { id: "me", name: "Ada", email: "ada@example.test", is_operator: false },
      tenant: { id: "t1", slug: "acme", name: "Acme", role: admin ? "admin" : "member", organization_role: orgAdmin ? "org_admin" : null, organization_id: "o1" },
    },
    capabilities: {
      administersWorkspace: admin,
      administersOrganization: orgAdmin,
      isOperator: operator,
      canManageConnectorApps: connectorApps,
      inOrganization,
      features: {},
    },
    isOperator: operator,
  } as unknown as ReturnType<typeof useAuth>);
}

const grant = (overrides: Partial<ServiceGrant> = {}): ServiceGrant => ({
  service: "example",
  name: "Example",
  access: "write",
  tool_mode: "deny",
  tools: [],
  effective_tools: [],
  account_changed: false,
  resources: {},
  reach: null,
  summary: "builder can read and write Example.",
  ...overrides,
});

const agent = (overrides: Partial<ServiceAgent> = {}): ServiceAgent => ({
  agent_id: "a1",
  name: "builder",
  granted: false,
  grant: null,
  grantable: true,
  addressing_open: false,
  ...overrides,
});

interface Call {
  method: string;
  path: string;
  body: unknown;
}

/** A reply other than 200, for the routes that need one. */
class Reply {
  constructor(
    readonly status: number,
    readonly body: unknown,
  ) {}
}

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
      const route = routes[key];
      const reply = typeof route === "function" ? route() : route;
      if (reply instanceof Reply) return new Response(JSON.stringify(reply.body), { status: reply.status });
      return new Response(JSON.stringify(reply), { status: 200 });
    }),
  );
  return calls;
}

function server(
  connection: ServiceConnection,
  agents: ServiceAgent[] = [],
  workspace: ServiceInWorkspace | null = null,
  extra: Record<string, unknown> = {},
) {
  return answer({
    "GET /service-connections": { connections: [connection] },
    "GET /agents": [],
    "GET /agents/avatar-settings": { third_party_avatars_enabled: false },
    [`GET /service-connections/${connection.slug}/agents`]: agents,
    ...(workspace ? { [`GET /service-connections/${connection.slug}/workspace`]: workspace } : {}),
    ...extra,
  });
}

function Where() {
  const location = useLocation();
  return <output data-testid="where">{location.pathname}</output>;
}

function Query() {
  return <output data-testid="query">{useLocation().search}</output>;
}

function renderPage(slug = "example", state: unknown = null, search = "") {
  return render(
    <MemoryRouter initialEntries={[{ pathname: `/connectors/${slug}`, search, state }]}>
      <Routes>
        <Route
          path="/connectors/:connectorId"
          element={
            <>
              <ConnectorPage />
              <Query />
            </>
          }
        />
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("a connector's page", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("says who you are connected as, and the facts about the connector", async () => {
    signedIn();
    server(
      serviceConnection({
        status: "active",
        consent: "write",
        external_identity: "ada-example",
        can_revoke: true,
      }),
    );
    renderPage();

    expect(await screen.findByText("Connected as ada-example · Read and write")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Disconnect" })).toBeTruthy();
    const general = screen.getByRole("heading", { name: "General" }).closest("section") as HTMLElement;
    expect(within(general).getByText("Sign in at Example")).toBeTruthy();
    expect(within(general).getByText("1 hour")).toBeTruthy();
    expect(within(general).getByRole("link", { name: /Privacy policy/ })).toHaveProperty(
      "href",
      "https://example.test/privacy",
    );
    expect(within(general).getByText("https://mcp.example.test/mcp")).toBeTruthy();
  });

  it("warns before signing in through Switch's app while the vendor still verifies it", async () => {
    signedIn();
    server(
      serviceConnection({
        slug: "google-workspace",
        name: "Google Workspace",
        publisher: "Google",
        web_sign_in: true,
        sign_in_app: "server",
        app_in_review: true,
      }),
    );
    renderPage("google-workspace");

    expect(await screen.findByRole("button", { name: "Connect Google Workspace" })).toBeTruthy();
    expect(screen.getByTestId("app-in-review").textContent).toContain(
      "Google will warn that this app isn't verified",
    );
    expect(screen.getByTestId("app-in-review").textContent).toContain("choose the link that starts Go to and ends (unsafe)");
    const general = screen.getByRole("heading", { name: "General" }).closest("section") as HTMLElement;
    expect(within(general).getByText("Sign in at Google, through Switch's app")).toBeTruthy();
  });

  it("says nothing of a review once connected, or through the organization's app", async () => {
    signedIn();
    server(
      serviceConnection({
        slug: "google-workspace",
        name: "Google Workspace",
        publisher: "Google",
        web_sign_in: true,
        status: "active",
        sign_in_app: "organization",
        app_in_review: false,
      }),
    );
    renderPage("google-workspace");

    const general = (await screen.findByRole("heading", { name: "General" })).closest("section") as HTMLElement;
    expect(within(general).getByText("Sign in at Google, through your organization's app")).toBeTruthy();
    expect(screen.queryByTestId("app-in-review")).toBeNull();
  });

  it("sends a sign-in to Switch Console, where it can finish", async () => {
    signedIn();
    server(serviceConnection());
    renderPage();

    expect(await screen.findByText("Connect from Switch Console")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Disconnect" })).toBeNull();
  });

  it("takes a key here, checked before it is stored", async () => {
    signedIn();
    const calls = server(
      serviceConnection({
        slug: "datadog",
        name: "Datadog",
        auth_type: "api_key",
        key: {
          fields: [
            { name: "api_key", label: "API key", secret: true, help: null, choices: null },
            { name: "site", label: "Site", secret: false, help: null, choices: ["datadoghq.com", "datadoghq.eu"] },
          ],
          help_url: null,
        },
      }),
      [],
      null,
      { "PUT /service-connections/datadog/key": { warning: null, external_identity: "org-1" } },
    );
    renderPage("datadog");

    fireEvent.click(await screen.findByRole("button", { name: "Add keys" }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Datadog" });
    fireEvent.change(within(dialog).getByLabelText("API key"), { target: { value: "dd-key" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Connect" }));

    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "PUT",
        path: "/service-connections/datadog/key",
        body: { fields: { api_key: "dd-key", site: "datadoghq.com" } },
      }),
    );
    expect(await screen.findByText("Connected Datadog.")).toBeTruthy();
  });

  it("names the saved keys in one line, and replaces them from the page's actions", async () => {
    signedIn();
    server(
      serviceConnection({
        slug: "marketo",
        name: "Marketo",
        auth_type: "api_key",
        status: "active",
        can_revoke: true,
        method: "keys",
        key: {
          fields: [
            { name: "munchkin_id", label: "Munchkin ID", secret: false, help: null, choices: null },
            { name: "client_id", label: "Client ID", secret: true, help: null, choices: null },
            { name: "client_secret", label: "Client secret", secret: true, help: null, choices: null },
          ],
          help_url: null,
        },
      }),
    );
    renderPage("marketo");

    expect(await screen.findByText("Client ID and Client secret saved. Switch never shows them again.")).toBeTruthy();
    expect(screen.queryByRole("textbox")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Replace keys" }));
    expect(await screen.findByRole("dialog")).toBeTruthy();
  });

  it("says the organization turned it off, and only its admins can change that", async () => {
    signedIn({ admin: true, orgAdmin: true });
    server(
      serviceConnection({ workspace_enabled: false, organization_locked: true, decided_by: "organization_locked" }),
      [],
      { people: [], agents: [] },
    );
    renderPage();

    expect(
      await screen.findByText(/Switched off in Acme by your organization, for every workspace/),
    ).toBeTruthy();
    expect(screen.getByRole("link", { name: "Organization settings" })).toHaveProperty(
      "pathname",
      "/settings/org/connectors",
    );
    expect(screen.queryByText("Connect from Switch Console")).toBeNull();
  });

  it("says a workspace admin turned it off, who can turn it back on, and where it is set", async () => {
    signedIn();
    server(serviceConnection({ workspace_enabled: false, decided_by: "workspace" }));
    renderPage();

    expect(
      await screen.findByText(/Switched off in Acme by a workspace admin.*A workspace admin can turn it on/),
    ).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Workspace settings" })).toBeNull();
    expect(screen.getByRole("link", { name: "Settings › Connectors" })).toHaveProperty("pathname", "/settings/connectors");
  });

  it("greys the way to connect one that is off here, saying why on it", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true, workspace_enabled: false, decided_by: "workspace" }));
    renderPage();

    const connect = (await screen.findByRole("button", { name: "Connect" })) as HTMLButtonElement;
    expect(connect.disabled).toBe(true);
    expect(connect.parentElement?.getAttribute("title")).toMatch(/^Switched off in Acme by a workspace admin/);
    expect(screen.getByText("Off in this workspace")).toBeTruthy();

    cleanup();
    server(serviceConnection({ auth_type: "api_key", connectable: false, unavailable_reason: "Example can't be connected here." }));
    renderPage();
    const keys = (await screen.findByRole("button", { name: "Add keys" })) as HTMLButtonElement;
    expect(keys.disabled).toBe(true);
    expect(keys.parentElement?.getAttribute("title")).toBe("Example can't be connected here.");
  });

  it("says a key that never expires is disabled by policy, with nothing to press", async () => {
    signedIn({ admin: true });
    server(
      serviceConnection({
        auth_type: "api_key",
        connectable: false,
        unavailable_code: "key_never_expires",
        unavailable_reason: "Example only issues keys that never expire, and this Switch server doesn't allow those.",
      }),
    );
    renderPage();

    expect(await screen.findByText("Disabled by policy")).toBeTruthy();
    expect(screen.getByText(/this Switch server doesn't allow those/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Add keys" })).toBeNull();
    expect(screen.queryByText("Agent access lasts")).toBeNull();
  });

  it("says a connector not built yet is coming, not off, and claims nothing of how it signs in", async () => {
    signedIn({ admin: true });
    server(serviceConnection({ enabled: false, workspace_enabled: false, decided_by: "workspace" }));
    renderPage();

    expect(await screen.findByText("Coming soon")).toBeTruthy();
    expect(screen.queryByText(/A workspace admin can turn it on/)).toBeNull();
    expect(screen.queryByRole("button", { name: /^Connect( |$)/ })).toBeNull();
    expect(screen.queryByRole("link", { name: "Workspace settings" })).toBeNull();
    expect(screen.queryByText("Sign-in")).toBeNull();
    expect(screen.queryByText("Agent access lasts")).toBeNull();
  });

  it("lets a workspace admin turn it on from here, then reads the page again", async () => {
    signedIn({ admin: true });
    let on = false;
    const calls = answer({
      "GET /service-connections": () => ({
        connections: [serviceConnection({ workspace_enabled: on, decided_by: "workspace" })],
      }),
      "GET /service-connections/example/agents": [],
      "GET /service-connections/example/workspace": { people: [], agents: [] },
      "PUT /workspace/services/example": () => {
        on = true;
        return { warning: null };
      },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Turn on" })).toBeNull());
    expect(calls).toContainEqual({ method: "PUT", path: "/workspace/services/example", body: { enabled: true } });
    expect(screen.queryByText(/Switched off in Acme/)).toBeNull();
  });

  it("shows why turning it on was refused", async () => {
    signedIn({ admin: true });
    server(serviceConnection({ workspace_enabled: false, decided_by: "workspace" }), [], { people: [], agents: [] }, {
      "PUT /workspace/services/example": new Reply(409, { detail: "Your organization locked it off." }),
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    expect(await screen.findByText("Your organization locked it off.")).toBeTruthy();
  });

  it("sends whoever sets up the connector apps to set up one that isn't, and tells everyone else who can", async () => {
    const unset = serviceConnection({
      connectable: false,
      unavailable_code: "app_not_set_up",
      unavailable_reason: "Switch's Example app isn't set up. Whoever runs Switch can set it up.",
    });
    signedIn({ connectorApps: true });
    server(unset);
    renderPage();

    const setUp = await screen.findByRole("link", { name: "Set up" });
    expect(setUp).toHaveProperty("pathname", "/settings/org/connector-apps");
    expect(setUp).toHaveProperty("search", "?set_up=example");
    cleanup();

    signedIn({ orgAdmin: true, inOrganization: true });
    server(unset);
    renderPage();
    const own = await screen.findByRole("link", { name: "Set up" });
    expect(own).toHaveProperty("pathname", "/settings/org/connectors");
    expect(own).toHaveProperty("search", "?tab=apps&app=example&setup=example");
    expect(screen.getByText("Set up Example's app for your organization once, and everyone in it can connect Example.")).toBeTruthy();
    cleanup();

    signedIn();
    server(unset);
    renderPage();
    expect(await screen.findByText("Waiting on whoever runs Switch to set up Example's app.")).toBeTruthy();
    expect(screen.getByText("Needs setup")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Set up" })).toBeNull();
  });

  it("shows a member their own agents, and adds one", async () => {
    signedIn();
    const calls = server(
      serviceConnection({ status: "active", consent: "write", can_revoke: true }),
      [
        agent({ agent_id: "a1", name: "builder", granted: true, grant: grant() }),
        agent({ agent_id: "a2", name: "planner" }),
        agent({ agent_id: "a3", name: "standalone", grantable: false }),
      ],
      null,
      {
        "PUT /agents/a2/service-grants/example": { grant: grant(), warning: null },
        "GET /agents": [
          agentListEntry({ id: "a1", connector_type: "Codex CLI", icon_url: "https://example.com/builder.png"  }),
          agentListEntry({ id: "a2", connector_type: "Claude Code", icon_url: "https://example.com/planner.png"  }),
        ],
      },
    );
    renderPage();

    const card = await screen.findByTestId("connector-agent-a1");
    expect(card.querySelector("img")?.getAttribute("src")).toBe("https://example.com/builder.png");
    expect(within(card).getByText("Codex CLI · On").getAttribute("title")).toContain(
      "builder can read and write Example.",
    );
    // A card with nothing to fix keeps its Remove button, with no menu.
    expect(within(card).getByRole("button", { name: "Remove" })).toBeTruthy();
    expect(within(card).queryByRole("button", { name: "builder actions" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Add agent" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.mouseDown(within(dialog).getByLabelText("Your agent"));
    // An agent on its own runtime can't be granted a connector, so isn't offered.
    expect(screen.queryByRole("option", { name: "standalone" })).toBeNull();
    const planner = await screen.findByRole("option", { name: "planner" });
    expect(planner.querySelector("img")?.getAttribute("src")).toBe("https://example.com/planner.png");
    fireEvent.click(planner);
    // The chosen agent's picture stays in the field.
    expect(dialog.querySelector("img")?.getAttribute("src")).toBe("https://example.com/planner.png");
    fireEvent.click(within(dialog).getByRole("button", { name: "Add" }));

    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "PUT",
        path: "/agents/a2/service-grants/example",
        body: { resources: {} },
      }),
    );
  });

  it("adds an agent to GitHub on the repositories picked, and names them on its card", async () => {
    signedIn();
    const github = {
      status: "connected",
      login: "ada-gh",
      install_url: "https://github.com/apps/example/installations/new",
      sso_hidden_organizations: [],
      installations: [
        {
          id: 7,
          account: "example-org",
          repositories: [
            { id: 70, name: "example-org/project" },
            { id: 71, name: "example-org/docs" },
          ],
        },
      ],
    };
    const calls = server(
      serviceConnection({
        slug: "github",
        name: "GitHub",
        pass_through: false,
        status: "active",
        consent: "write",
        can_revoke: true,
      }),
      [
        agent({
          agent_id: "a1",
          name: "builder",
          granted: true,
          grant: grant({ service: "github", access: "read", resources: { installation_id: 7, repository_ids: [70] } }),
        }),
        agent({ agent_id: "a2", name: "planner" }),
      ],
      null,
      {
        "GET /provider-connections/github": github,
        "PUT /agents/a2/service-grants/github": { grant: grant(), warning: null },
      },
    );
    renderPage("github");

    const card = await screen.findByTestId("connector-agent-a1");
    expect(await within(card).findByText("1 repository · Read")).toBeTruthy();
    expect(within(card).getByRole("button", { name: "Manage" })).toBeTruthy();
    expect(within(card).getByRole("button", { name: "Remove" })).toBeTruthy();
    expect(within(card).queryByRole("button", { name: "builder actions" })).toBeNull();
    expect(await screen.findByText("2 repositories on example-org")).toBeTruthy();
    expect(screen.getByRole("link", { name: /Manage on GitHub/ }).getAttribute("href")).toBe(
      "https://github.com/apps/example/installations/new",
    );
    fireEvent.click(screen.getByRole("button", { name: "Add agent" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.mouseDown(within(dialog).getByLabelText("Your agent"));
    fireEvent.click(await screen.findByRole("option", { name: "planner" }));
    fireEvent.click(await within(dialog).findByRole("checkbox", { name: "example-org/docs" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Grant" }));

    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "PUT",
        path: "/agents/a2/service-grants/github",
        body: { access: "read", resources: { installation_id: 7, repository_ids: [71] } },
      }),
    );
  });

  describe("GitHub's setup steps after signing in through the App", () => {
    const signedInThroughApp = serviceConnection({
      slug: "github",
      name: "GitHub",
      pass_through: false,
      status: "active",
      method: "oauth",
      consent: "write",
      can_revoke: true,
    });
    const reach = (installations: unknown[], extra: Record<string, unknown> = {}) => ({
      status: "connected",
      method: "oauth",
      login: "ada-gh",
      install_url: "https://github.com/apps/example/installations/new",
      installations,
      sso_hidden_organizations: [],
      ...extra,
    });
    const installation = { id: 7, account: "example-org", repositories: [{ id: 70, name: "example-org/project" }] };

    it("asks for the install, and ticks it once GitHub reports one", async () => {
      signedIn();
      let installed = false;
      server(signedInThroughApp, [agent({ agent_id: "a1", name: "builder" })], null, {
        "GET /provider-connections/github": () => reach(installed ? [installation] : []),
      });
      renderPage("github");

      const steps = await screen.findByRole("region", { name: "Set up GitHub" });
      expect(within(steps).getByText("ada-gh")).toBeTruthy();
      const install = within(steps).getByRole("link", { name: /Install on GitHub/ });
      expect(install.getAttribute("href")).toBe("https://github.com/apps/example/installations/new");
      expect(within(steps).getByText("Available once repositories appear.")).toBeTruthy();
      fireEvent.click(install);
      expect(await within(steps).findByText(/Waiting for GitHub/)).toBeTruthy();

      installed = true;
      fireEvent.focus(window);
      expect(await within(steps).findByText("1 repository")).toBeTruthy();
      expect(within(steps).getByText("Add an agent below.")).toBeTruthy();
      expect(within(steps).queryByText(/Waiting for GitHub/)).toBeNull();
    });

    it("sends someone with no agent to add to Agents", async () => {
      signedIn();
      server(signedInThroughApp, [], null, {
        "GET /provider-connections/github": reach([installation]),
      });
      renderPage("github");

      const steps = await screen.findByRole("region", { name: "Set up GitHub" });
      expect(within(steps).getByText(/You have no agent to add yet/)).toBeTruthy();
      expect(within(steps).getByRole("link", { name: "Create one" }).getAttribute("href")).toBe("/agents");
      expect(within(steps).queryByText("Add an agent below.")).toBeNull();
    });

    it("names the organizations single sign-on hides", async () => {
      signedIn();
      server(signedInThroughApp, [], null, {
        "GET /provider-connections/github": reach([], { sso_hidden_organizations: ["example-org"] }),
      });
      renderPage("github");

      const steps = await screen.findByRole("region", { name: "Set up GitHub" });
      expect(within(steps).getByText("Single sign-on hides example-org. Reconnect and authorize it.")).toBeTruthy();
    });

    it("goes once the App reaches a repository and an agent uses it", async () => {
      signedIn();
      server(
        signedInThroughApp,
        [
          agent({
            agent_id: "a1",
            name: "builder",
            granted: true,
            grant: grant({ service: "github", access: "read", resources: { installation_id: 7, repository_ids: [70] } }),
          }),
        ],
        null,
        { "GET /provider-connections/github": reach([installation]) },
      );
      renderPage("github");

      expect(await screen.findByTestId("connector-agent-a1")).toBeTruthy();
      await waitFor(() => expect(screen.getByText("1 repository · Read")).toBeTruthy());
      expect(screen.queryByRole("region", { name: "Set up GitHub" })).toBeNull();
    });

    it("is not shown for a token, which installs nothing", async () => {
      signedIn();
      server({ ...signedInThroughApp, method: "token", pass_through: true }, [], null, {
        "GET /provider-connections/github": { ...reach([]), method: "token" },
      });
      renderPage("github");

      expect(await screen.findByRole("region", { name: "Agents" })).toBeTruthy();
      expect(screen.queryByRole("region", { name: "Set up GitHub" })).toBeNull();
    });
  });

  it("shows an admin every agent and everyone else connected, and revokes one", async () => {
    signedIn({ admin: true });
    const calls = server(
      serviceConnection({ status: "active", consent: "write", can_revoke: true }),
      [],
      {
        people: [
          { user_id: "me", name: "Ada", status: "active", connected_at: "2026-11-01T09:00:00Z", agents: 0, can_revoke: false },
          { user_id: "u2", name: "Bob", status: "active", connected_at: "2026-11-03T09:00:00Z", agents: 2, can_revoke: true },
        ],
        agents: [
          { agent_id: "b1", name: "bobs-agent", owner_id: "u2", owner_name: "Bob", grant: grant(), addressing_open: true },
        ],
      },
      {
        "DELETE /service-connections/example/people/u2": { warning: null },
        "GET /agents": [agentListEntry({ id: "b1", connector_type: "Codex CLI" })],
      },
    );
    renderPage();

    const card = await screen.findByTestId("connector-agent-b1");
    expect(within(card).getByText(/^Codex CLI · Bob · /)).toBeTruthy();
    // Others can have Bob's agent act as Bob: the admin is told, in Bob's name.
    expect(within(card).getByText("Others can address it; it would act as Bob.")).toBeTruthy();
    // Nobody grants on someone else's connector, admins included.
    expect(within(card).queryByRole("button", { name: "Remove" })).toBeNull();
    const people = screen.getByRole("region", { name: "Connected in Acme" });
    expect(within(people).queryByText("Ada")).toBeNull();
    const bob = within(people).getByTestId("connected-u2");
    expect(within(bob).getByText("Connected 2026-11-03 · 2 agents using it")).toBeTruthy();
    expect(within(bob).queryByText("Suspended")).toBeNull();
    fireEvent.click(within(bob).getByRole("button", { name: "Revoke" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Revoke Bob's Example access?")).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Revoke" }));

    await waitFor(() =>
      expect(calls.map((c) => `${c.method} ${c.path}`)).toContain(
        "DELETE /service-connections/example/people/u2",
      ),
    );
  });

  it("marks everyone's connection suspended while the workspace has it off", async () => {
    signedIn({ admin: true });
    server(serviceConnection({ workspace_enabled: false, decided_by: "workspace" }), [], {
      people: [
        { user_id: "u2", name: "Bob", status: "active", connected_at: "2026-11-03T09:00:00Z", agents: 0, can_revoke: true },
      ],
      agents: [],
    });
    renderPage();

    const bob = await screen.findByTestId("connected-u2");
    expect(within(bob).getByText("Suspended")).toBeTruthy();
  });

  it("says on its card what a grant goes without, and links where that is added", async () => {
    signedIn();
    const withheld = grant({
      service: "github",
      resources: { installation_id: 7, repository_ids: [70], repository_names: ["example-org/project"] },
      reach: {
        state: "ok",
        checked_at: null,
        repositories: [{ id: 70, name: "example-org/project", state: "ok", reason: null, fix_url: null }],
      },
      withheld_permissions: [
        {
          permission: "issues",
          level: "write",
          given: null,
          missing_from: "app",
          account: "example-org",
          url: "https://github.com/organizations/example-org/settings/apps/example-switch",
        },
      ],
    });
    server(
      serviceConnection({ slug: "github", name: "GitHub", pass_through: false, status: "active", consent: "write" }),
      [agent({ agent_id: "a1", name: "builder", granted: true, grant: withheld })],
      null,
      {
        "GET /provider-connections/github": {
          status: "connected",
          method: "oauth",
          login: "ada-gh",
          install_url: "https://github.com/apps/example/installations/new",
          sso_hidden_organizations: [],
          installations: [{ id: 7, account: "example-org", repositories: [{ id: 70, name: "example-org/project" }] }],
        },
      },
    );
    renderPage("github");

    const card = await screen.findByTestId("connector-agent-a1");
    const line = within(card).getByTestId("connector-agent-withheld-a1");
    expect(line.textContent).toContain("No Issues for now");
    expect(line.getAttribute("title")).toContain("the Switch GitHub App doesn't ask for it yet");
    expect(within(line).getByRole("link", { name: "App settings" }).getAttribute("href")).toBe(
      "https://github.com/organizations/example-org/settings/apps/example-switch",
    );
    expect(within(card).queryByTestId("connector-agent-warning-a1")).toBeNull();
  });

  it("marks a grant short of repositories, and fixes it from its card", async () => {
    signedIn();
    const reach = {
      state: "partial" as const,
      checked_at: "2026-12-01T09:00:00Z",
      repositories: [
        { id: 70, name: "example-org/project", state: "ok" as const, reason: null, fix_url: null },
        { id: 71, name: "example-org/third-one", state: "ok" as const, reason: null, fix_url: null },
        { id: 73, name: "example-org/fourth", state: "ok" as const, reason: null, fix_url: null },
        {
          id: 72,
          name: "example-org/gone",
          state: "missing" as const,
          reason: "not_in_installation" as const,
          fix_url: "https://github.com/organizations/example-org/settings/installations/7",
        },
      ],
    };
    const short = grant({
      service: "github",
      resources: { installation_id: 7, repository_ids: [70, 71], repository_names: ["example-org/project", "example-org/third-one"] },
      reach,
    });
    const dropped = {
      ...short,
      reach: { ...reach, state: "ok" as const, repositories: reach.repositories.filter((r) => r.state === "ok") },
    };
    const calls = server(
      serviceConnection({ slug: "github", name: "GitHub", pass_through: false, status: "active", consent: "write" }),
      [agent({ agent_id: "a1", name: "builder", granted: true, grant: short })],
      null,
      {
        "GET /provider-connections/github": {
          status: "connected",
          method: "oauth",
          login: "ada-gh",
          install_url: "https://github.com/apps/example/installations/new",
          sso_hidden_organizations: [],
          installations: [{ id: 7, account: "example-org", repositories: [{ id: 70, name: "example-org/project" }] }],
        },
        "POST /agents/a1/service-grants/github/check": { grant: short },
        "POST /agents/a1/service-grants/github/drop": { grant: dropped },
      },
    );
    renderPage("github");

    const card = await screen.findByTestId("connector-agent-a1");
    // Two repositories, the one not reached first, then the rest behind "+2 more".
    // Each by its own name, the full name its title; the rest are named on hover.
    const chips = within(card).getByTestId("connector-agent-repos-a1");
    expect(chips.textContent).toBe("goneproject+2 more");
    expect(within(card).getByTitle("example-org/project")).toBeTruthy();
    expect(within(card).getByTitle("example-org/third-one, example-org/fourth")).toBeTruthy();
    expect(within(card).getByTestId("connector-agent-warning-a1").textContent).toBe("Partial access · 3 of 4 repositories");
    // Only a card with something to fix changes: Fix access, with Manage and Remove in its menu.
    expect(within(card).queryByRole("button", { name: "Manage" })).toBeNull();
    expect(within(card).queryByRole("button", { name: "Remove" })).toBeNull();
    fireEvent.click(within(card).getByRole("button", { name: "builder actions" }));
    expect(await screen.findByRole("menuitem", { name: "Manage" })).toBeTruthy();
    expect(screen.getByRole("menuitem", { name: "Remove" })).toBeTruthy();
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect((await screen.findByTestId("grants-fix-banner")).textContent).toBe(
      "builder can't reach everything it was granted on GitHub.Use Fix access on each one.",
    );

    // Checked with GitHub once as the page opens.
    await waitFor(() => expect(calls.some((c) => c.path === "/agents/a1/service-grants/github/check")).toBe(true));
    fireEvent.click(within(card).getByRole("button", { name: "Fix access" }));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() =>
      expect(calls.filter((c) => c.path === "/agents/a1/service-grants/github/check")).toHaveLength(2),
    );
    const missing = within(dialog).getByTestId("missing-repository-72");
    expect(missing.textContent).toContain("The App is installed on example-org, but not given this repository.");
    expect(within(missing).getByRole("link", { name: "Add on GitHub" }).getAttribute("href")).toBe(
      "https://github.com/organizations/example-org/settings/installations/7",
    );
    fireEvent.click(within(missing).getByRole("button", { name: "Drop" }));
    // Asked first, in the row, naming how to get it back.
    expect(missing.textContent).toContain("Drop it from builder's grant? You can grant it again later.");
    expect(calls.some((c) => c.path === "/agents/a1/service-grants/github/drop")).toBe(false);
    expect(within(missing).getByRole("button", { name: "Cancel" })).toBeTruthy();
    fireEvent.click(within(missing).getByRole("button", { name: "Drop" }));
    await waitFor(() =>
      expect(calls.find((c) => c.path === "/agents/a1/service-grants/github/drop")?.body).toEqual({
        repository_ids: [72],
      }),
    );
    expect(await within(dialog).findByText("builder reaches every repository it was granted.")).toBeTruthy();
  });

  it("tells an admin who can fix someone else's grant short of repositories", async () => {
    signedIn({ admin: true });
    server(serviceConnection({ slug: "github", name: "GitHub", pass_through: false }), [], {
      people: [],
      agents: [
        {
          agent_id: "b1",
          name: "bobs-agent",
          owner_id: "u2",
          owner_name: "Bob",
          grant: grant({
            service: "github",
            resources: { installation_id: null, repository_ids: [], repository_names: [] },
            reach: {
              state: "no_access",
              checked_at: null,
              repositories: [
                { id: 90, name: "bob-org/app", state: "missing", reason: "app_not_installed", fix_url: null },
              ],
            },
          }),
          addressing_open: false,
        },
      ],
    });
    renderPage("github");

    const card = await screen.findByTestId("connector-agent-b1");
    expect(within(card).getByTestId("connector-agent-warning-b1").textContent).toBe("No access · Bob can fix this");
    expect(within(card).queryByRole("button", { name: "Fix access" })).toBeNull();
    // The banner is for the viewer's own agents.
    expect(screen.queryByTestId("grants-fix-banner")).toBeNull();
  });

  it("counts the repositories of someone else's GitHub grant rather than listing their numbers", async () => {
    signedIn({ admin: true });
    server(
      serviceConnection({ slug: "github", name: "GitHub", pass_through: false }),
      [],
      {
        people: [],
        agents: [
          {
            agent_id: "b1",
            name: "bobs-agent",
            owner_id: "u2",
            owner_name: "Bob",
            grant: grant({ service: "github", resources: { installation_id: 9, repository_ids: [90, 91] } }),
            addressing_open: false,
          },
        ],
      },
    );
    renderPage("github");

    const card = await screen.findByTestId("connector-agent-b1");
    expect(within(card).getByText(/^Bob · 2 repositories · /)).toBeTruthy();
    expect(within(card).queryByText(/repository 90/)).toBeNull();
  });

  it("says the lists failed to load rather than that nobody uses it", async () => {
    signedIn({ admin: true });
    answer({
      "GET /service-connections": { connections: [serviceConnection({ status: "active", consent: "write" })] },
      "GET /agents": [],
      "GET /service-connections/example/agents": [],
    });
    renderPage();

    expect(await screen.findByText("unmocked GET /service-connections/example/workspace")).toBeTruthy();
    expect(screen.queryByText(/uses Example yet/)).toBeNull();
    expect(screen.queryByRole("region", { name: "Agents" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Connected in Acme" })).toBeNull();
  });

  it("disconnects after asking, counting the agents that lose it", async () => {
    signedIn();
    const calls = server(
      serviceConnection({ status: "active", consent: "read", can_revoke: true }),
      [
        agent({ agent_id: "a1", granted: true, grant: grant() }),
        agent({ agent_id: "a2", name: "planner", granted: true, grant: grant() }),
        agent({ agent_id: "a3", name: "idle" }),
      ],
      null,
      { "DELETE /service-connections/example": { warning: null } },
    );
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Disconnect" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/^All 2 agents you granted access lose it immediately/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Disconnect" }));

    await waitFor(() =>
      expect(calls.map((c) => `${c.method} ${c.path}`)).toContain("DELETE /service-connections/example"),
    );
  });

  it("moves GitHub between its App and a token in place, keeping App grants", async () => {
    signedIn();
    const token = pastedConnector().paste[0]!;
    const github = (overrides: Partial<ServiceConnection>) =>
      serviceConnection({
        slug: "github",
        name: "GitHub",
        web_sign_in: true,
        status: "active",
        consent: "write",
        can_revoke: true,
        paste: [token],
        ...overrides,
      });
    const appGrant = grant({
      service: "github",
      resources: { installation_id: 7, repository_ids: [70], repository_names: ["example-org/project"] },
      reach: {
        state: "ok",
        checked_at: null,
        repositories: [{ id: 70, name: "example-org/project", state: "ok", reason: null, fix_url: null }],
      },
    });

    // Through the App: a token can be used instead, and the dialog says what happens to grants.
    server(github({ method: "oauth", pass_through: false }), [], null, {
      "GET /provider-connections/github": { status: "not_connected" },
    });
    const { unmount } = renderPage("github");
    fireEvent.click(await screen.findByRole("button", { name: "Use a token instead" }));
    expect((await screen.findByRole("dialog")).textContent).toContain(SWITCH_TO_TOKEN_NOTE);
    unmount();

    // On a token: back to the App, and an App grant says it gives no access meanwhile.
    server(github({ method: "token", pass_through: true }), [agent({ agent_id: "a1", granted: true, grant: appGrant })]);
    renderPage("github");
    expect(await screen.findByRole("button", { name: "Sign in with the GitHub App instead" })).toBeTruthy();
    const dormant = await screen.findByTestId("connector-agent-warning-a1");
    expect(dormant.textContent).toBe("Paused while GitHub is on a token");
    // The page says why once, without a button of its own: the way back is in the header.
    const paused = screen.getByTestId("grants-paused-notice");
    expect(paused.textContent).toContain("Repository grants are paused while GitHub is on a token");
    expect(within(paused).queryByRole("button")).toBeNull();
    expect(screen.queryByTestId("grants-fix-banner")).toBeNull();
    expect(screen.queryByRole("button", { name: "Fix access" })).toBeNull();
  });

  it("says nothing is paused where every grant was made on the token", async () => {
    signedIn();
    server(
      serviceConnection({
        slug: "github",
        name: "GitHub",
        status: "active",
        consent: "write",
        method: "token",
        pass_through: true,
        web_sign_in: true,
      }),
      [agent({ agent_id: "a1", name: "builder", granted: true, grant: grant({ service: "github", name: "GitHub" }) })],
    );
    renderPage("github");
    await screen.findByTestId("connector-agent-a1");
    expect(screen.queryByTestId("grants-paused-notice")).toBeNull();
    expect(screen.queryByTestId("connector-agent-warning-a1")).toBeNull();
  });

  it("marks a grant made for another account as giving no access, and fixes it from one dialog", async () => {
    signedIn();
    const calls = server(
      serviceConnection({ status: "active", consent: "write", can_revoke: true, external_identity: "ada-example" }),
      [
        agent({ agent_id: "a1", name: "builder", granted: true, grant: grant({ account_changed: true }) }),
        agent({ agent_id: "a2", name: "planner", granted: true, grant: grant() }),
      ],
      null,
      { "PUT /agents/a1/service-grants/example": { grant: grant(), warning: null } },
    );
    renderPage();

    // A status line on its card; the reasons are in the dialog.
    const card = await screen.findByTestId("connector-agent-a1");
    expect(within(card).getByTestId("connector-agent-warning-a1").textContent).toBe(
      "No access · granted as another Example account",
    );
    expect(screen.queryByTestId("connector-agent-warning-a2")).toBeNull();
    // One banner over the cards, with nothing to close: it stands until the grant is fixed.
    const banner = screen.getByTestId("grants-fix-banner");
    expect(banner.textContent).toBe("builder can't reach everything it was granted on Example.Use Fix access on each one.");
    expect(within(banner).queryByRole("button")).toBeNull();

    fireEvent.click(within(card).getByRole("button", { name: "Fix access" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByTestId("account-changed-intro").textContent).toBe(
      accountChangedIntro("builder", "Example", "ada-example"),
    );
    expect(within(dialog).getByText("Keep ada-example")).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Grant again" }));
    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "PUT",
        path: "/agents/a1/service-grants/example",
        body: { resources: {} },
      }),
    );
  });

  it("names the GitHub App in the sign-in line, and not while GitHub is on a token", async () => {
    signedIn();
    const github = (overrides: Partial<ServiceConnection>) =>
      serviceConnection({
        slug: "github",
        name: "GitHub",
        status: "active",
        consent: "write",
        can_revoke: true,
        app_source: "organization",
        github_app_slug: "acme-switch",
        ...overrides,
      });
    const provider = {
      "GET /provider-connections/github": {
        status: "connected",
        method: "oauth",
        login: "ada-gh",
        install_url: null,
        sso_hidden_organizations: [],
        installations: [],
        app: { slug: "acme-switch", url: "https://github.com/apps/acme-switch", source: "organization" },
      },
    };

    server(github({ method: "oauth", pass_through: false }), [], null, provider);
    const { unmount } = renderPage("github");
    const app = await screen.findByTestId("github-app-in-use");
    expect(app.textContent).toBe("acme-switch");
    expect(app.getAttribute("href")).toBe("https://github.com/apps/acme-switch");
    expect(app.parentElement?.textContent).toBe("Sign in with GitHub, through your organization's app (acme-switch)");
    expect(screen.queryByText("GitHub App")).toBeNull();
    unmount();

    server(github({ method: "token", pass_through: true }), [], null, provider);
    renderPage("github");
    expect(await screen.findByText("A token you pasted")).toBeTruthy();
    expect(screen.queryByTestId("github-app-in-use")).toBeNull();
  });

  it("stops saying what GitHub reaches once it is disconnected", async () => {
    signedIn();
    const connected = serviceConnection({
      slug: "github",
      name: "GitHub",
      pass_through: false,
      status: "active",
      consent: "write",
      can_revoke: true,
    });
    let gone = false;
    server(connected, [], null, {
      "GET /service-connections": () => ({
        connections: [gone ? { ...connected, status: "not_connected", can_revoke: false } : connected],
      }),
      "GET /provider-connections/github": {
        status: "connected",
        method: "oauth",
        login: "ada-gh",
        install_url: null,
        sso_hidden_organizations: [],
        installations: [{ id: 7, account: "example-org", repositories: [{ id: 70, name: "example-org/project" }] }],
      },
      "DELETE /service-connections/github": () => {
        gone = true;
        return { warning: null };
      },
    });
    renderPage("github");

    expect(await screen.findByText(/example-org/)).toBeTruthy();
    fireEvent.click(await screen.findByRole("button", { name: "Disconnect" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Disconnect" }));
    await waitFor(() => expect(screen.queryByText(/example-org/)).toBeNull());
  });

  it("says a pasted token keeps working after disconnecting, and shows why it was not revoked", async () => {
    signedIn();
    const calls = server(
      pastedConnector({
        status: "active",
        can_revoke: true,
        method: "token",
        choices: { site: "datadoghq.eu" },
        external_identity: "ada@example.test",
      }),
      [],
      null,
      {
        "DELETE /service-connections/datadog": {
          warning: "Switch has forgotten the pasted Datadog token but cannot revoke it.",
        },
      },
    );
    renderPage("datadog");

    fireEvent.click(await screen.findByRole("button", { name: "Disconnect" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(/Switch forgets your personal access token but cannot revoke it/),
    ).toBeTruthy();
    expect(within(dialog).queryByText(/what was handed out to them is revoked/)).toBeNull();
    expect(within(dialog).getByRole("link", { name: "How to delete it" }).getAttribute("href")).toBe(
      "https://docs.example.test/tokens",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Disconnect" }));

    await waitFor(() =>
      expect(calls.map((c) => `${c.method} ${c.path}`)).toContain("DELETE /service-connections/datadog"),
    );
    expect(await screen.findByText("Switch has forgotten the pasted Datadog token but cannot revoke it.")).toBeTruthy();
  });

  it("links a pasted GitHub token's disconnect to the page it is deleted on", async () => {
    signedIn();
    const token = pastedConnector().paste[0]!;
    const page = "https://github.com/settings/personal-access-tokens";
    server(
      serviceConnection({
        slug: "github",
        name: "GitHub",
        publisher: "GitHub",
        status: "active",
        can_revoke: true,
        method: "token",
        external_identity: "octocat",
        paste: [{ ...token, manage_url: page }],
      }),
      [],
      null,
      {
        "DELETE /service-connections/github": {
          warning: `Switch has forgotten the pasted GitHub token but cannot revoke it. Delete it in GitHub to stop it working: ${page}`,
        },
      },
    );
    renderPage("github");

    fireEvent.click(await screen.findByRole("button", { name: "Disconnect" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("link", { name: "Delete it in GitHub" }).getAttribute("href")).toBe(page);
    expect(within(dialog).queryByRole("link", { name: "How to delete it" })).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Disconnect" }));

    const shown = "github.com/settings/personal\u2011access\u2011tokens";
    expect((await screen.findByRole("link", { name: shown })).getAttribute("href")).toBe(page);
  });

  it("goes back to the page that opened it", async () => {
    signedIn();
    server(serviceConnection());
    renderPage("example", { back: { label: "Connectors", to: "/settings/org/connectors" } });

    fireEvent.click(await screen.findByRole("button", { name: "Connectors" }));

    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe("/settings/org/connectors"),
    );
  });

  it("points a replaced connector at the ones that replace it, and keeps its connection", async () => {
    signedIn();
    const old = serviceConnection({
      slug: "workspace",
      name: "Workspace",
      web_sign_in: true,
      status: "active",
      consent: "write",
      can_revoke: true,
      replaced_by: ["drive", "docs"],
    });
    answer({
      "GET /service-connections": {
        connections: [
          old,
          serviceConnection({ slug: "drive", name: "Drive" }),
          serviceConnection({ slug: "docs", name: "Docs" }),
        ],
      },
      "GET /agents": [],
      "GET /agents/avatar-settings": { third_party_avatars_enabled: false },
      "GET /service-connections/workspace/agents": [],
    });
    renderPage("workspace");

    const notice = await screen.findByTestId("replaced-by-notice");
    expect(within(notice).getByRole("link", { name: "Drive" }).getAttribute("href")).toBe("/connectors/drive");
    expect(within(notice).getByRole("link", { name: "Docs" }).getAttribute("href")).toBe("/connectors/docs");
    expect(notice.textContent).toContain("Your Workspace sign-in keeps working until you disconnect it.");
    expect(screen.queryByRole("button", { name: /^(Connect Workspace|Reconnect)/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Disconnect" })).toBeTruthy();

    // The product's page starts afresh: nothing of Workspace's, such as its
    // Disconnect, stays on it while it loads.
    fireEvent.click(within(notice).getByRole("link", { name: "Docs" }));
    expect(screen.queryByRole("button", { name: "Disconnect" })).toBeNull();
    expect(await screen.findByRole("heading", { name: "Docs" })).toBeTruthy();
  });

  it("says a lapsed replaced connection stopped working, and offers no way to reconnect it", async () => {
    signedIn();
    const old = serviceConnection({
      slug: "workspace",
      name: "Workspace",
      web_sign_in: true,
      status: "needs_reauthorization",
      consent: "write",
      can_revoke: true,
      replaced_by: ["drive"],
    });
    answer({
      "GET /service-connections": {
        connections: [old, serviceConnection({ slug: "drive", name: "Drive" })],
      },
      "GET /agents": [],
      "GET /agents/avatar-settings": { third_party_avatars_enabled: false },
      "GET /service-connections/workspace/agents": [],
    });
    renderPage("workspace");

    const notice = await screen.findByTestId("replaced-by-notice");
    expect(notice.textContent).toContain("Your Workspace sign-in stopped working, and it can't be reconnected.");
    expect(notice.textContent).not.toContain("keeps working");
    expect(screen.queryByText(/Reconnect to/)).toBeNull();
    expect(screen.queryByRole("button", { name: /^(Connect Workspace|Reconnect)/ })).toBeNull();
  });

  it("says what a limited connector leaves out", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true, access_limit: "Reaches only files created through this connection." }), []);
    renderPage();

    expect(await screen.findByText("Limited")).toBeTruthy();
    expect(screen.getByText("Reaches only files created through this connection.")).toBeTruthy();
  });

  it("says when there is no such connector", async () => {
    signedIn();
    server(serviceConnection());
    renderPage("nowhere");

    expect(await screen.findByText("There is no connector named nowhere.")).toBeTruthy();
  });
});

describe("connecting from a connector's page", () => {
  const originalLocation = window.location;
  const assign = vi.fn();

  beforeEach(() => {
    Object.defineProperty(window, "location", { configurable: true, writable: true, value: { ...originalLocation, assign } });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    sessionStorage.clear();
    assign.mockClear();
    Object.defineProperty(window, "location", { configurable: true, writable: true, value: originalLocation });
  });

  it("leaves for a sign-in that comes back here", async () => {
    signedIn();
    const calls = server(serviceConnection({ web_sign_in: true }), [], null, {
      "POST /service-connections/example/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-1"));
    expect(calls.map((call) => `${call.method} ${call.path}`)).toContain("POST /service-connections/example/flows/web");
    expect(screen.queryByText("Connect from Switch Console")).toBeNull();
  });

  it("asks which level to connect at once Connect is pressed, and signs in for the one picked", async () => {
    signedIn();
    const calls = server(serviceConnection({ web_sign_in: true, connect_levels: ["read", "write"] }), [], null, {
      "POST /service-connections/example/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" },
    });
    renderPage();

    await screen.findByRole("button", { name: /^Connect / });
    expect(screen.queryByTestId("connect-level-choice")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Connect / }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Example" });
    const choice = within(dialog).getByTestId("connect-level-choice");
    expect(within(choice).getByRole("button", { name: "Read only" }).getAttribute("aria-pressed")).toBe("true");
    expect(within(choice).getByRole("button", { name: "Read and write" }).getAttribute("aria-pressed")).toBe("false");
    expect(choice.textContent).toContain("View what you can in Example, without changing it.");
    fireEvent.click(within(choice).getByRole("button", { name: "Read and write" }));
    expect(within(choice).getByRole("button", { name: "Read and write" }).getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(within(choice).getByRole("button", { name: "Read only" }));
    expect(calls.some((call) => call.method === "POST")).toBe(false);
    fireEvent.click(within(dialog).getByRole("button", { name: /^Continue to / }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-1"));
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({ choices: {}, level: "read" });
  });

  it("reconnects starting at the level connected at before", async () => {
    signedIn();
    const calls = server(
      serviceConnection({
        web_sign_in: true,
        connect_levels: ["read", "write"],
        status: "needs_reauthorization",
        consent: "read",
      }),
      [],
      null,
      { "POST /service-connections/example/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" } },
    );
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Reconnect/ }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Example" });
    const choice = within(dialog).getByTestId("connect-level-choice");
    expect(within(choice).getByRole("button", { name: "Read only" }).getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(within(dialog).getByRole("button", { name: /^Continue to / }));
    await waitFor(() => expect(assign).toHaveBeenCalled());
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({ choices: {}, level: "read" });
  });

  it("offers Reconnect on a sign-in that still works", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true, connect_levels: ["read", "write"], status: "active", consent: "read" }), []);
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Reconnect/ }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Example" });
    const choice = within(dialog).getByTestId("connect-level-choice");
    expect(within(choice).getByRole("button", { name: "Read only" }).getAttribute("aria-pressed")).toBe("true");
  });

  it("names the agents that moving a Read connection to Read and write lets write, and says to keep the account", async () => {
    signedIn();
    server(
      serviceConnection({ web_sign_in: true, connect_levels: ["read", "write"], status: "active", consent: "read" }),
      [agent({ name: "builder", granted: true }), agent({ agent_id: "a2", name: "helper", granted: true }), agent({ agent_id: "a3", name: "idle" })],
    );
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Reconnect/ }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Example" });
    expect(dialog.textContent).toContain("Switching Example accounts disables all agent access until re-enabled.");
    const choice = within(dialog).getByTestId("connect-level-choice");
    expect(within(choice).queryByTestId("connect-level-raises")).toBeNull();
    fireEvent.click(within(choice).getByRole("button", { name: "Read and write" }));
    expect(within(choice).getByTestId("connect-level-raises").textContent).toBe(
      "builder and helper will be able to write as you. Turn it off for an agent first if it should only read.",
    );
  });

  it("says nothing of keeping the account on a first connect", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true, connect_levels: ["read", "write"] }), []);
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Example" });
    expect(dialog.textContent).not.toContain("Switching Example accounts");
  });

  it("asks no level, and names none, where the connector offers none", async () => {
    signedIn();
    const calls = server(serviceConnection({ web_sign_in: true, connect_levels: [] }), [], null, {
      "POST /service-connections/example/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    await waitFor(() => expect(assign).toHaveBeenCalled());
    expect(screen.queryByTestId("connect-level-choice")).toBeNull();
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({ choices: {} });
  });

  it("asks for the site a sign-in needs, starting at the one connected with before", async () => {
    signedIn();
    server(
      serviceConnection({
        web_sign_in: true,
        status: "needs_reauthorization",
        choices: { site: "eu.example.test" },
        sign_in_choices: [
          { name: "site", label: "Example site", secret: false, help: null, choices: ["example.test", "eu.example.test"] },
        ],
      }),
      [],
      null,
      { "POST /service-connections/example/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" } },
    );
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Reconnect/ }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Example" });
    expect(within(dialog).getByRole("combobox", { name: "Example site" }).textContent).toBe("eu.example.test");
    fireEvent.click(within(dialog).getByRole("button", { name: "Sign in at Example" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-1"));
    const posted = vi
      .mocked(fetch)
      .mock.calls.find(([input, init]) => String(input).endsWith("/example/flows/web") && init?.method === "POST");
    expect(JSON.parse(String(posted?.[1]?.body))).toEqual({ choices: { site: "eu.example.test" } });
  });

  it("shows the account an app pins as fixed, not as a choice", async () => {
    signedIn();
    server(
      serviceConnection({
        web_sign_in: true,
        sign_in_choices: [
          { name: "account", label: "Account", secret: false, help: null, choices: ["myorg-myaccount"], pinned: true },
        ],
      }),
      [],
      null,
      { "POST /service-connections/example/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" } },
    );
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Example" });
    expect(within(dialog).queryByRole("combobox")).toBeNull();
    expect((within(dialog).getByRole("textbox", { name: "Account" }) as HTMLInputElement).readOnly).toBe(true);
    expect(within(dialog).getByText(/Your administrator set up where Example signs in/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Sign in at Example" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-1"));
    const posted = vi
      .mocked(fetch)
      .mock.calls.find(([input, init]) => String(input).endsWith("/example/flows/web") && init?.method === "POST");
    expect(JSON.parse(String(posted?.[1]?.body))).toEqual({ choices: { account: "myorg-myaccount" } });
  });

  it("signs in to GitHub through its own App's flow", async () => {
    signedIn();
    const calls = server(serviceConnection({ slug: "github", name: "GitHub", web_sign_in: true }), [], null, {
      "POST /provider-connections/github/flows/web": { id: "flow-2", url: "https://switch.example.test/gh?state=flow-2" },
    });
    renderPage("github");

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/gh?state=flow-2"));
    expect(calls.map((call) => `${call.method} ${call.path}`)).toContain("POST /provider-connections/github/flows/web");
  });

  it("offers a fresh sign-in when the connection needs one", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true, status: "needs_reauthorization", can_revoke: true }), [], null, {
      "POST /service-connections/example/flows/web": { id: "flow-9", url: "https://switch.example.test/authorize?state=flow-9" },
    });
    renderPage();

    expect(await screen.findByText("It needs a fresh sign-in before agents can use it again.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Reconnect" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-9"));
  });

  it("says it connected on the way back, then forgets the sign-in", async () => {
    signedIn();
    const calls = server(serviceConnection({ web_sign_in: true }), [], null, {
      "GET /service-connections/example/flows/flow-1": {
        status: "connected",
        account: "ada@example.test",
        error: null,
        warning: null,
      },
      "DELETE /service-connections/example/flows/flow-1": {},
    });
    renderPage("example", null, "?sign_in=flow-1");

    expect(await screen.findByText("Connected to Example as ada@example.test.")).toBeTruthy();
    await waitFor(() =>
      expect(calls.map((call) => `${call.method} ${call.path}`)).toContain(
        "DELETE /service-connections/example/flows/flow-1",
      ),
    );
    await waitFor(() => expect(screen.getByTestId("query").textContent).toBe(""));
  });

  it("opens Add agent once the sign-in it came back from connected", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true, status: "active", can_revoke: true }), [agent()], null, {
      "GET /service-connections/example/flows/flow-1": { status: "connected", account: null, error: null, warning: null },
      "DELETE /service-connections/example/flows/flow-1": {},
    });
    renderPage("example", null, "?sign_in=flow-1");

    expect(await screen.findByRole("dialog", { name: "Add an agent to Example" })).toBeTruthy();
  });

  it("opens Add agent as it arrives just connected, says what connecting said, and forgets it", async () => {
    signedIn();
    server(serviceConnection({ status: "active", can_revoke: true }), [agent()]);
    renderPage("example", { toast: "Connected Example.", notice: "Example limits this key to reading." }, "?addAgents=1");

    expect(await screen.findByRole("dialog", { name: "Add an agent to Example" })).toBeTruthy();
    expect(screen.getByText("Connected Example.")).toBeTruthy();
    expect(screen.getByText("Example limits this key to reading.")).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId("query").textContent).toBe(""));
  });

  it("opens nothing as it arrives just connected when there is no agent to add", async () => {
    signedIn();
    server(serviceConnection({ status: "active", can_revoke: true }), [agent({ granted: true, grant: grant() })]);
    renderPage("example", null, "?addAgents=1");

    expect(await screen.findByTestId("connector-agent-a1")).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId("query").textContent).toBe(""));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("says why a sign-in failed on the way back", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true }), [], null, {
      "GET /service-connections/example/flows/flow-1": {
        status: "failed",
        account: null,
        error: "This Example account is already linked to another Switch user in this workspace. Remove that link first.",
        warning: null,
      },
      "DELETE /service-connections/example/flows/flow-1": {},
    });
    renderPage("example", null, "?sign_in=flow-1");

    expect(await screen.findByText(/already linked to another Switch user/)).toBeTruthy();
  });

  const allowList = {
    admin: "An Example admin",
    steps: "In Example, open Settings and add Switch's address.",
    docs: "https://docs.example.test/allow",
    callback_url: "https://switch.example.test/gateway/service-connections/example/flows/callback",
  };

  it("offers a manual step or a direct sign-in, with the admin's steps on request", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true, manual_sign_in: true, web_allow_list: allowList }), [], null, {
      "POST /service-connections/example/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Example" });
    expect((within(dialog).getByRole("radio", { name: /Sign in with a manual step/ }) as HTMLInputElement).checked).toBe(true);
    expect(within(dialog).getByRole("link", { name: "Connect in Switch Console" }).getAttribute("href")).toMatch(
      /^switchdash:\/\/open\/connections\?server=.*&workspace=t1$/,
    );
    expect(within(dialog).queryByLabelText("Switch's address")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Admin approval instructions" }));
    expect((within(dialog).getByLabelText("Switch's address") as HTMLInputElement).value).toBe(allowList.callback_url);
    expect(within(dialog).getByRole("link", { name: "Example's instructions" }).getAttribute("href")).toBe(allowList.docs);

    fireEvent.click(within(dialog).getByRole("radio", { name: /Sign in directly/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Sign in at Example" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-1"));
  });

  it("connects with the address pasted back from a manual step", async () => {
    signedIn();
    const calls = server(serviceConnection({ manual_sign_in: true }), [], null, {
      "POST /service-connections/example/flows/paste": { id: "flow-7", url: "https://vendor.example.test/authorize?state=flow-7" },
      "POST /service-connections/example/flows/flow-7/paste": { status: "connected" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));

    const step = await screen.findByText("Complete these three steps to connect your account.").then(() => screen.getByRole("dialog"));
    expect(within(step).queryByRole("radio", { name: /Sign in directly/ })).toBeNull();
    expect(within(step).getByRole("link", { name: /Connect in Switch Console instead/ })).toBeTruthy();
    expect(within(step).getByRole("link", { name: "Get Switch Console" })).toBeTruthy();
    expect(within(step).getByRole("link", { name: /Sign in to Example/ }).getAttribute("href")).toBe(
      "https://vendor.example.test/authorize?state=flow-7",
    );
    expect(assign).not.toHaveBeenCalled();
    fireEvent.change(within(step).getByLabelText("Paste the address"), {
      target: { value: "http://127.0.0.1:39231/callback?code=abc&state=flow-7" },
    });
    fireEvent.click(within(step).getByRole("button", { name: "Connect" }));

    expect(await screen.findByText("Example is connected.")).toBeTruthy();
    const pasted = calls.find((call) => call.method === "POST" && call.path.endsWith("/flow-7/paste"));
    expect(pasted?.body).toEqual({ address: "http://127.0.0.1:39231/callback?code=abc&state=flow-7" });
  });

  it("comes back to the paste step after a reload, until it is closed", async () => {
    signedIn();
    server(serviceConnection({ manual_sign_in: true }), [], null, {
      "POST /service-connections/example/flows/paste": { id: "flow-7", url: "https://vendor.example.test/authorize?state=flow-7" },
    });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    await screen.findByText("Complete these three steps to connect your account.").then(() => screen.getByRole("dialog"));

    cleanup();
    renderPage();
    const step = await screen.findByText("Complete these three steps to connect your account.").then(() => screen.getByRole("dialog"));
    expect(within(step).getByRole("link", { name: /Sign in to Example/ }).getAttribute("href")).toBe(
      "https://vendor.example.test/authorize?state=flow-7",
    );
    fireEvent.click(within(step).getByRole("button", { name: "Cancel" }));

    cleanup();
    renderPage();
    await screen.findByRole("button", { name: /^Connect / });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  async function pasteInto(reply: Reply) {
    signedIn();
    server(serviceConnection({ manual_sign_in: true }), [], null, {
      "POST /service-connections/example/flows/paste": { id: "flow-7", url: "https://vendor.example.test/authorize?state=flow-7" },
      "POST /service-connections/example/flows/flow-7/paste": reply,
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    const step = await screen.findByText("Complete these three steps to connect your account.").then(() => screen.getByRole("dialog"));
    fireEvent.change(within(step).getByLabelText("Paste the address"), { target: { value: "127.0.0.1:39231/x?code=a" } });
    fireEvent.click(within(step).getByRole("button", { name: "Connect" }));
    return step;
  }

  it("asks to start again when a pasted sign-in has ended", async () => {
    const step = await pasteInto(
      new Reply(410, { detail: "This sign-in has ended. It expired, was declined, or a newer one replaced it. Start again." }),
    );
    expect(await within(step).findByText(/This sign-in has ended/)).toBeTruthy();
    expect(within(step).getByRole("button", { name: "Start again" })).toBeTruthy();
  });

  it("says why the vendor refused, and asks to start again, rather than wait for another paste", async () => {
    const step = await pasteInto(new Reply(410, { detail: "Example sign-in was cancelled." }));
    expect(await within(step).findByText("Example sign-in was cancelled.")).toBeTruthy();
    expect(within(step).getByRole("button", { name: "Start again" })).toBeTruthy();
  });

  it("keeps the paste step open for another try when only the address was wrong", async () => {
    const step = await pasteInto(new Reply(400, { detail: "That isn't the address Example sent you to." }));
    expect(await within(step).findByText("That isn't the address Example sent you to.")).toBeTruthy();
    expect(within(step).queryByRole("button", { name: "Start again" })).toBeNull();
  });

  it("says again what the vendor's admin must allow when a sign-in fails", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true, web_allow_list: allowList }), [], null, {
      "GET /service-connections/example/flows/flow-1": { status: "pending", account: null, error: null, warning: null },
      "DELETE /service-connections/example/flows/flow-1": {},
    });
    renderPage("example", null, "?sign_in=flow-1");

    expect(await screen.findByText("The Example sign-in didn't finish. Connect again.")).toBeTruthy();
    expect(screen.getByText(/An Example admin must allow Switch's address/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Open Switch Console" })).toBeTruthy();
  });

  it("says a sign-in that never came back didn't finish, and one that expired has", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true }), [], null, {
      "GET /service-connections/example/flows/flow-1": { status: "pending", account: null, error: null, warning: null },
      "DELETE /service-connections/example/flows/flow-1": {},
    });
    renderPage("example", null, "?sign_in=flow-1");
    expect(await screen.findByText("The Example sign-in didn't finish. Connect again.")).toBeTruthy();

    cleanup();
    server(serviceConnection({ web_sign_in: true }), [], null, {
      "GET /service-connections/example/flows/flow-2": new Reply(410, { detail: "Sign-in was interrupted." }),
    });
    renderPage("example", null, "?sign_in=flow-2");
    expect(await screen.findByText("That Example sign-in has expired. Connect again.")).toBeTruthy();
  });

  it("keeps Back leading to the page that opened it across the vendor's sign-in", async () => {
    signedIn();
    server(serviceConnection({ web_sign_in: true }), [], null, {
      "POST /service-connections/example/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" },
      "GET /service-connections/example/flows/flow-1": {
        status: "connected",
        account: "ada@example.test",
        error: null,
        warning: null,
      },
      "DELETE /service-connections/example/flows/flow-1": {},
    });
    renderPage("example", { back: { label: "planner", to: "/agents/a1" } });
    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    await waitFor(() => expect(assign).toHaveBeenCalled());
    cleanup();

    // The vendor sends the browser back by a fresh load, with no history state.
    renderPage("example", null, "?sign_in=flow-1");
    expect(await screen.findByText("Connected to Example as ada@example.test.")).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId("query").textContent).toBe(""));
    fireEvent.click(screen.getByRole("button", { name: "planner" }));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/agents/a1"));
  });

  it("doesn't take the Back kept for another connector's sign-in", async () => {
    signedIn();
    window.sessionStorage.setItem(
      "switch.connectorBackAfterSignIn",
      JSON.stringify({ service: "other", back: { label: "planner", to: "/agents/a1" }, at: Date.now() }),
    );
    server(serviceConnection({ web_sign_in: true }), [], null, {
      "GET /service-connections/example/flows/flow-1": { status: "connected", account: null, error: null, warning: null },
      "DELETE /service-connections/example/flows/flow-1": {},
    });
    renderPage("example", null, "?sign_in=flow-1");

    expect(await screen.findByRole("button", { name: "Connectors" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "planner" })).toBeNull();
  });

  it("reads GitHub's outcome from its own flow", async () => {
    signedIn();
    server(serviceConnection({ slug: "github", name: "GitHub", web_sign_in: true }), [], null, {
      "GET /provider-connections/github/flows/flow-3": { status: "connected", login: "octocat", error: null, warning: null },
      "DELETE /provider-connections/github/flows/flow-3": {},
    });
    renderPage("github", null, "?sign_in=flow-3");

    expect(await screen.findByText("Connected to GitHub as octocat.")).toBeTruthy();
  });
});

describe("connecting by pasting a token in place of a sign-in", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("picks the site and pastes a token, checked before it is stored", async () => {
    signedIn();
    const calls = server(pastedConnector(), [], null, {
      "PUT /service-connections/datadog/paste": { warning: null, external_identity: "ada@example.test" },
    });
    renderPage("datadog");

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    expect(screen.queryByText("Connect from Switch Console")).toBeNull();
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/To sign in with your account instead, connect it from Switch Console/)).toBeTruthy();
    expect(within(dialog).getByText(/Expires on the date you set in Datadog\. Reaches what your token allows\./)).toBeTruthy();
    fireEvent.mouseDown(within(dialog).getByRole("combobox", { name: "Datadog site" }));
    fireEvent.click(await screen.findByRole("option", { name: "datadoghq.eu" }));
    const connect = within(dialog).getByRole("button", { name: "Connect" });
    expect((connect as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(within(dialog).getByLabelText("Personal access token"), { target: { value: " ddpat_example " } });
    fireEvent.click(connect);

    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "PUT",
        path: "/service-connections/datadog/paste",
        body: { method: "token", fields: { pat: "ddpat_example" }, choices: { site: "datadoghq.eu" } },
      }),
    );
    expect(await screen.findByText("Connected Datadog.")).toBeTruthy();
  });

  it("sets GitHub's App and a token side by side, with a link to a token made for Switch", async () => {
    signedIn();
    const token = pastedConnector().paste[0]!;
    const calls = server(
      serviceConnection({
        slug: "github",
        name: "GitHub",
        publisher: "GitHub",
        web_sign_in: true,
        pass_through: false,
        paste: [
          {
            ...token,
            help_url: "https://docs.github.com/tokens",
            create_url: "https://github.com/settings/personal-access-tokens/new?name=Switch&expires_in=30&contents=write",
            tip: "Org repositories? Set Resource owner to the org.",
          },
        ],
      }),
      [],
      null,
      { "PUT /service-connections/github/paste": { warning: null, external_identity: "octocat" } },
    );
    renderPage("github");

    const choices = await screen.findByRole("region", { name: "Connect GitHub" });
    expect(within(choices).getByRole("region", { name: "Switch GitHub App" })).toBeTruthy();
    expect(within(choices).getByText("Agents act as you, on every repo the token reaches")).toBeTruthy();
    expect(within(choices).getByRole("button", { name: "Sign in with GitHub" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Connect( |$)/ })).toBeNull();
    fireEvent.click(within(choices).getByRole("button", { name: "Use a token" }));
    const dialog = await screen.findByRole("dialog", { name: "Connect GitHub with a personal access token" });
    expect(within(dialog).queryByText(/connect it from Switch Console/)).toBeNull();
    expect(within(dialog).getByRole("link", { name: /Create a token in GitHub/ }).getAttribute("href")).toBe(
      "https://github.com/settings/personal-access-tokens/new?name=Switch&expires_in=30&contents=write",
    );
    expect(within(dialog).getByText("Code: read and write")).toBeTruthy();
    expect(within(dialog).getByText("Expires in 30 days")).toBeTruthy();
    expect(within(dialog).getByText("Org repositories? Set Resource owner to the org.")).toBeTruthy();
    fireEvent.change(within(dialog).getByLabelText("Personal access token"), {
      target: { value: "github_pat_example" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Connect" }));

    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "PUT",
        path: "/service-connections/github/paste",
        body: { method: "token", fields: { pat: "github_pat_example" }, choices: {} },
      }),
    );
    expect(await screen.findByText("Connected GitHub.")).toBeTruthy();
  });

  describe("on a server with no GitHub App", () => {
    const noApp = () => {
      const token = pastedConnector().paste[0]!;
      return serviceConnection({
        slug: "github",
        name: "GitHub",
        publisher: "GitHub",
        pass_through: false,
        web_sign_in: false,
        server_setup_needed: true,
        sign_in_unavailable_reason:
          "GitHub's connector app isn't set up on this server yet. Whoever runs Switch can set it up.",
        paste: [{ ...token, help_url: "https://docs.github.com/tokens" }],
      });
    };

    it("shows the App as not set up, and connects with a token", async () => {
      signedIn();
      server(noApp());
      renderPage("github");

      const choices = await screen.findByRole("region", { name: "Connect GitHub" });
      const app = within(choices).getByRole("region", { name: "Switch GitHub App" });
      expect(within(app).getByText("Not set up here")).toBeTruthy();
      expect(within(app).getByText(/Whoever runs Switch can set it up/)).toBeTruthy();
      expect(within(app).queryByRole("button")).toBeNull();
      expect(within(app).queryByRole("link")).toBeNull();
      const token = within(choices).getByRole("region", { name: "Personal access token" });
      expect(within(token).getByText("Available now")).toBeTruthy();
      expect(screen.getByText("A personal access token (the Switch GitHub App isn't set up here)")).toBeTruthy();
      // Only the token's button connects: no Connect beside the name.
      expect(screen.queryByRole("button", { name: /^Connect( |$)/ })).toBeNull();
      fireEvent.click(within(token).getByRole("button", { name: "Use a token" }));
      const dialog = await screen.findByRole("dialog", { name: "Connect GitHub with a personal access token" });
      expect(within(dialog).queryByText(/connect it from Switch Console/)).toBeNull();
    });

    it("asks someone signed in through an App that is gone to connect with a token", async () => {
      const reason =
        "GitHub was connected through an app that is no longer set up on this server. Connect it again with a personal access token.";
      signedIn();
      server({
        ...noApp(),
        status: "needs_reauthorization",
        method: "oauth",
        external_identity: "ada-gh",
        can_revoke: true,
        reconnect_code: "sign_in_unavailable",
        reconnect_reason: reason,
      });
      renderPage("github");

      expect(await screen.findByText(reason)).toBeTruthy();
      expect(screen.queryByText(/fresh sign-in/)).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Use a token" }));
      expect(await screen.findByRole("dialog", { name: "Connect GitHub with a personal access token" })).toBeTruthy();
    });

    it("offers whoever manages connector apps the way to set the App up", async () => {
      signedIn({ connectorApps: true });
      server(noApp());
      renderPage("github");

      const app = await screen.findByRole("region", { name: "Switch GitHub App" });
      expect(within(app).getByRole("link", { name: "Set up the App" }).getAttribute("href")).toBe(
        "/settings/org/connector-apps?set_up=github",
      );
    });
  });

  it("pastes keys instead where the server takes them", async () => {
    signedIn();
    const calls = server(pastedConnector(), [], null, {
      "PUT /service-connections/datadog/paste": { warning: null, external_identity: "org" },
    });
    renderPage("datadog");

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "API and application keys" }));
    expect(within(dialog).getByText(/Never expires; only Datadog can revoke it\./)).toBeTruthy();
    fireEvent.change(within(dialog).getByLabelText("API key"), { target: { value: "dd-api" } });
    fireEvent.change(within(dialog).getByLabelText("Application key"), { target: { value: "dd-app" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Connect" }));

    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "PUT",
        path: "/service-connections/datadog/paste",
        body: {
          method: "keys",
          fields: { api_key: "dd-api", application_key: "dd-app" },
          choices: { site: "datadoghq.com" },
        },
      }),
    );
  });

  it("says why the vendor refused what was pasted, in the dialog", async () => {
    signedIn();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input).replace(/^\/gateway/, "").split("?")[0];
        if ((init?.method ?? "GET") === "PUT")
          return new Response(JSON.stringify({ detail: "Datadog refused the token." }), { status: 400 });
        if (path === "/service-connections") return new Response(JSON.stringify({ connections: [pastedConnector()] }));
        return new Response(JSON.stringify([]));
      }),
    );
    renderPage("datadog");

    fireEvent.click(await screen.findByRole("button", { name: /^Connect / }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText("Personal access token"), { target: { value: "bad" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Connect" }));
    expect(await within(dialog).findByText("Datadog refused the token.")).toBeTruthy();
  });

  it("offers no sign-in over a working pasted token, which would drop its agents' grants", async () => {
    signedIn();
    server(
      pastedConnector({
        web_sign_in: true,
        status: "active",
        can_revoke: true,
        method: "token",
        choices: { site: "datadoghq.com" },
      }),
    );
    renderPage("datadog");

    expect(await screen.findByRole("button", { name: "Replace token" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Reconnect" })).toBeNull();
  });

  it("replaces keys the server no longer takes with a token", async () => {
    signedIn();
    const tokenOnly = pastedConnector().paste.filter((way) => way.method === "token");
    server(
      pastedConnector({
        paste: tokenOnly,
        status: "active",
        can_revoke: true,
        method: "keys",
        choices: { site: "datadoghq.com" },
        access_note: "Reaches what your keys allow.",
      }),
    );
    renderPage("datadog");

    fireEvent.click(await screen.findByRole("button", { name: "Replace token" }));
    expect(await screen.findByRole("dialog", { name: "Replace your Datadog token" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Replace keys" })).toBeNull();
  });

  it("replaces a token the vendor refused, at the site it was for", async () => {
    signedIn();
    const calls = server(
      pastedConnector({
        status: "needs_reauthorization",
        can_revoke: true,
        method: "token",
        choices: { site: "datadoghq.eu" },
        external_identity: "ada@example.test",
        access_note: "Reaches what your token allows.",
        reconnect_code: "token_refused",
        reconnect_reason: "Datadog refused your token. Paste a new one.",
      }),
      [],
      null,
      { "PUT /service-connections/datadog/paste": { warning: null, external_identity: "ada@example.test" } },
    );
    renderPage("datadog");

    expect(await screen.findByText("Connected as ada@example.test · Reaches what your token allows.")).toBeTruthy();
    expect(screen.getByText("Datadog refused your token. Paste a new one.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Replace token" }));
    const dialog = await screen.findByRole("dialog", { name: "Replace your Datadog token" });
    expect(within(dialog).queryByText(/connect it from Switch Console/)).toBeNull();
    fireEvent.change(within(dialog).getByLabelText("Personal access token"), { target: { value: "ddpat_new" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Replace token" }));
    await waitFor(() =>
      expect(calls).toContainEqual({
        method: "PUT",
        path: "/service-connections/datadog/paste",
        body: { method: "token", fields: { pat: "ddpat_new" }, choices: { site: "datadoghq.eu" } },
      }),
    );
    expect(await screen.findByText("Datadog is reconnected.")).toBeTruthy();
  });
});

describe("a custom connector's page", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  const custom = (overrides: Partial<NonNullable<ServiceConnection["custom"]>> = {}) =>
    serviceConnection({
      slug: "custom-0a1b2c3d",
      name: "Acme CRM",
      category: "CRM",
      description: "Accounts and deals.",
      publisher: "Acme",
      links: null,
      mcp_urls: ["https://mcp.acme.example/mcp"],
      custom: {
        audience: "workspace",
        added_by: { id: "u2", name: "Grace Hopper" },
        added_at: "2026-12-01T10:00:00Z",
        url: "https://mcp.acme.example/mcp",
        header_name: null,
        header_prefix: null,
        icon_data_url: null,
        can_edit: false,
        can_change_audience: false,
        ...overrides,
      },
    });

  it("says whose it is, who added it and its tools, and is read-only for others", async () => {
    signedIn();
    server({ ...custom(), status: "active", can_revoke: true }, [], null, {
      "GET /custom-connectors/custom-0a1b2c3d/tools": {
        tools: [
          { name: "search_accounts", description: "", changes_data: false },
          { name: "update_deal", description: "", changes_data: true },
        ],
      },
    });
    renderPage("custom-0a1b2c3d");

    expect(await screen.findByRole("heading", { name: "Acme CRM" })).toBeTruthy();
    expect(screen.getAllByText("Custom").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Shared").length).toBeGreaterThan(0);
    const general = screen.getByRole("heading", { name: "General" }).closest("section") as HTMLElement;
    expect(within(general).getByText("Grace Hopper")).toBeTruthy();
    expect(within(general).getByText("Everyone in Acme")).toBeTruthy();
    expect(within(general).getByText("No links yet.")).toBeTruthy();
    expect(within(general).queryByRole("button", { name: "Add links" })).toBeNull();
    const tools = screen.getByRole("region", { name: "Tools" });
    expect(await within(tools).findByText("update_deal")).toBeTruthy();
    expect(within(tools).getByText("1 tool changes data. They are marked.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
  });

  it("connects one that takes no credentials, and removes it for everyone once confirmed", async () => {
    signedIn();
    const calls = server({ ...custom({ audience: "personal", can_edit: true }), auth_type: "none" }, [], null, {
      "POST /custom-connectors/custom-0a1b2c3d/connect": null,
      "DELETE /custom-connectors/custom-0a1b2c3d": { warnings: [] },
    });
    renderPage("custom-0a1b2c3d");

    expect(await screen.findByText("Connect Acme CRM to see its tools.")).toBeTruthy();
    expect(screen.getAllByText("Custom").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Only you").length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole("button", { name: "Connect Acme CRM" }));
    await waitFor(() =>
      expect(calls).toContainEqual({ method: "POST", path: "/custom-connectors/custom-0a1b2c3d/connect", body: undefined }),
    );
    expect(await screen.findByText("Connected Acme CRM.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    const dialog = await screen.findByRole("dialog", { name: "Remove Acme CRM?" });
    expect(within(dialog).getByText(/Everyone connected to Acme CRM is disconnected, and every agent loses access to it/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/connectors"));
    expect(calls).toContainEqual({ method: "DELETE", path: "/custom-connectors/custom-0a1b2c3d", body: undefined });
  });

  it("opens Add agent once connected here", async () => {
    signedIn();
    let connection = { ...custom({ audience: "personal" }), auth_type: "none" as const };
    server(connection, [agent()], null, {
      "GET /service-connections": () => ({ connections: [connection] }),
      "POST /custom-connectors/custom-0a1b2c3d/connect": () => {
        connection = { ...connection, status: "active" as const, can_revoke: true };
        return null;
      },
      "GET /custom-connectors/custom-0a1b2c3d/tools": { tools: [] },
    });
    renderPage("custom-0a1b2c3d");

    fireEvent.click(await screen.findByRole("button", { name: "Connect Acme CRM" }));
    expect(await screen.findByRole("dialog", { name: "Add an agent to Acme CRM" })).toBeTruthy();
  });

  it("says what Switch could not revoke once it is removed, before leaving", async () => {
    signedIn();
    const warning = "Switch has forgotten the Acme CRM key but cannot revoke it. Revoke it in Acme CRM if it should stop working.";
    server({ ...custom({ audience: "personal", can_edit: true }), status: "active", can_revoke: true }, [], null, {
      "GET /custom-connectors/custom-0a1b2c3d/tools": { tools: [] },
      "DELETE /custom-connectors/custom-0a1b2c3d": { warnings: [warning] },
    });
    renderPage("custom-0a1b2c3d");

    fireEvent.click(await screen.findByRole("button", { name: "Remove" }));
    const confirm = await screen.findByRole("dialog", { name: "Remove Acme CRM?" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Remove" }));

    const removed = await screen.findByRole("dialog", { name: "Acme CRM is removed" });
    expect(within(removed).getByText(warning)).toBeTruthy();
    expect(screen.queryByTestId("where")).toBeNull();
    fireEvent.click(within(removed).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/connectors"));
  });
});
