import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AppRoutes } from "./App";
import { freeBetaShownKey } from "./components/FreeBeta";
import { preferReducedMotion } from "./test/reducedMotion";
import type { Session, TenantMembership } from "./data/api";
import { AuthProvider } from "./data/AuthContext";
import { gatewayFetch } from "./data/gatewayFetch";
import type { FeatureFlagKey } from "./data/featureFlags";
import {
  clearPendingInvite,
  keepSignOutNotice,
  markSignedOut,
  noteHandOff,
  readSignOutNotice,
  signedOutOnPurpose,
  keepInviteForConfirmation, storePendingInvite,
} from "./data/sessionState";
import { leaveFor } from "./pages/auth/handOff";
import { forgetGetStartedVisit } from "./pages/get-started/CloudWarmUp";

// jsdom navigates nowhere; the tests watch where sign-in would have gone.
vi.mock("./pages/auth/handOff", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./pages/auth/handOff")>()),
  leaveFor: vi.fn(),
}));
import { OPERATOR_ELSEWHERE, keepLinkForSignIn } from "./data/workspaceLink";

// Before each test, since some unstub every global after theirs.
beforeEach(() => preferReducedMotion());

const acme: TenantMembership = {
  id: "t1",
  slug: "acme",
  name: "Acme",
  role: "admin",
  organization_role: "org_admin",
  organization_id: "o1",
  archived_at: null,
};
// A second workspace of Acme Group, so the breadcrumb names both.
const design: TenantMembership = {
  id: "t3",
  slug: "design",
  name: "Design",
  role: "member",
  organization_role: "member",
  organization_id: "o1",
  archived_at: null,
};
const beta: TenantMembership = {
  id: "t2",
  slug: "beta",
  name: "Beta Co",
  role: "member",
  organization_role: "member",
  organization_id: "o2",
  archived_at: null,
};

function session(overrides: Partial<Session>): Session {
  return {
    user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
    tenant: null,
    tenants: [],
    state: "needs_workspace",
    can_create_workspace: true,
    can_add_workspace: false,
    invite_email_enabled: false,
    can_manage_connector_apps: false,
    ...overrides,
  };
}

type Routes = Record<string, [number, unknown]>;

/** Every request answers from `routes` by path; anything else is a 404 so an
 * unexpected call shows up as a failure rather than hanging. */
function mockFetch(routes: Routes) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input).replace(/^\/gateway/, "").split("?")[0];
      const [status, body] = routes[path] ?? [404, { detail: `unmocked ${path}` }];
      return new Response(JSON.stringify(body), { status });
    }),
  );
}

type Role = "member" | "workspace_admin" | "org_admin" | "operator";

/** What the server answers for someone signed in to Acme as `role`: the
 * session, the deployment's flags, and the workspace with its `administers`. */
function signedInAs(
  role: Role,
  {
    flags = [],
    inOrganization = true,
    tenants = [],
    canDelete = false,
    canManageConnectorApps = role === "operator",
  }: {
    flags?: FeatureFlagKey[];
    inOrganization?: boolean;
    tenants?: TenantMembership[];
    canDelete?: boolean;
    // The operator may set up the deployment's connector apps, and the admins
    // of its only organization while it has no other.
    canManageConnectorApps?: boolean;
  } = {},
): Routes {
  const tenant: TenantMembership = {
    ...acme,
    role: role === "member" ? "member" : "admin",
    organization_role: !inOrganization ? null : role === "org_admin" ? "org_admin" : "member",
    organization_id: inOrganization ? "o1" : null,
    archived_at: null,
  };
  return {
    "/auth/session": [
      200,
      session({
        state: "ready",
        tenant,
        tenants: [tenant, ...tenants],
        user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: role === "operator" },
        can_manage_connector_apps: canManageConnectorApps,
      }),
    ],
    "/feature-flags": [200, { flags: flags.map((key) => ({ key, enabled: true })) }],
    "/auth/me/license": [200, { version: "v1", accepted_version: "v1", accepted_at: null }],
    "/organizations": [
      200,
      [
        { id: "o1", slug: "acme-group", name: "Acme Group", role: tenant.organization_role },
        { id: "o2", slug: "beta-holdings", name: "Beta Holdings", role: "member" },
      ],
    ],
    "/tenants/counts": [
      200,
      [
        { id: "t1", users: 3, agents: 2 },
        { id: "t2", users: 1, agents: 0 },
      ],
    ],
    "/tenants/current": [
      200,
      {
        id: "t1",
        slug: "acme",
        name: "Acme",
        role: tenant.role,
        administers: role !== "member",
        can_delete: canDelete,
        can_manage_data_protection: canDelete,
      },
    ],
  };
}

function LocationProbe() {
  const { pathname, search, hash } = useLocation();
  return <output data-testid="location">{`${pathname}${search}${hash}`}</output>;
}

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <AppRoutes />
        <LocationProbe />
      </AuthProvider>
    </MemoryRouter>,
  );
}

/** The rail's links by their names: the label under each glyph, or, for
 * one shown as a glyph alone, its accessible name. */
async function railLabels(): Promise<string[]> {
  const rail = await screen.findByRole("navigation", { name: "Main" });
  return within(rail)
    .getAllByRole("link")
    .map((link) => link.getAttribute("aria-label") ?? link.textContent ?? "");
}

async function menuLabels(area: string): Promise<string[]> {
  const menu = await screen.findByRole("navigation", { name: area });
  return within(menu)
    .getAllByRole("link")
    .map((link) => link.textContent ?? "");
}

async function landsOn(path: string) {
  await waitFor(() => expect(screen.getByTestId("location").textContent).toBe(path));
}

const authConfig = {
  oidc_enabled: true,
  oidc_provider_label: "Example SSO",
  password_login_enabled: true,
  signup_mode: "open",
};

afterEach(() => {
  cleanup();
  clearPendingInvite();
  window.localStorage.clear();
  window.sessionStorage.clear();
  vi.unstubAllGlobals();
});

describe("AppRoutes", () => {
  it("sends a signed-out visitor to sign in", async () => {
    mockFetch({ "/auth/session": [401, { detail: "Not authenticated" }], "/auth/config": [200, authConfig] });
    renderAt("/agents");
    expect(await screen.findByRole("heading", { name: "Sign in to Switch Rooms" })).toBeTruthy();
    expect(
      await screen.findByText(
        "New to Switch? Signing in creates your account, and you can create a workspace or join one.",
      ),
    ).toBeTruthy();
  });

  it("keeps an invite link through sign-in", async () => {
    mockFetch({ "/auth/session": [401, { detail: "Not authenticated" }], "/auth/config": [200, authConfig] });
    renderAt("/invite#token=abc");
    expect(await screen.findByText("Sign in to accept your invitation.")).toBeTruthy();
    expect(window.sessionStorage.getItem("switch.pendingInvite")).toBe("abc");
  });

  it("offers to create a workspace to someone in none", async () => {
    mockFetch({ "/auth/session": [200, session({})], "/feature-flags": [200, { flags: [] }] });
    renderAt("/");
    expect(await screen.findByText("Welcome to Switch")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Create organization" })).toBeTruthy();
  });

  it("only offers an invite when workspaces cannot be created", async () => {
    mockFetch({
      "/auth/session": [200, session({ can_create_workspace: false })],
      "/feature-flags": [200, { flags: [] }],
    });
    renderAt("/");
    expect(await screen.findByText(/Ask a workspace admin for an invite link/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Create organization" })).toBeNull();
  });

  it("asks someone in several workspaces to choose", async () => {
    mockFetch({
      "/auth/session": [200, session({ state: "needs_selection", tenants: [acme, beta] })],
      "/feature-flags": [200, { flags: [] }],
    });
    renderAt("/agents");
    expect(await screen.findByText("Choose a workspace")).toBeTruthy();
    expect(screen.getByText("Acme")).toBeTruthy();
    expect(screen.getByText("Beta Co")).toBeTruthy();
  });

  it("puts a pending invite before everything else", async () => {
    storePendingInvite("abc");
    mockFetch(signedInAs("org_admin"));
    renderAt("/agents");
    expect(await screen.findByText("Join a workspace")).toBeTruthy();
  });

  it("drops a pending invite on sign-out, so the next person does not inherit it", async () => {
    storePendingInvite("abc");
    keepInviteForConfirmation("abc", "u1");
    mockFetch({
      ...signedInAs("org_admin"),
      "/auth/logout": [200, { ok: true }],
      "/auth/config": [200, authConfig],
    });
    renderAt("/");
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("heading", { name: "Sign in to Switch Rooms" })).toBeTruthy();
    expect(window.sessionStorage.getItem("switch.pendingInvite")).toBeNull();
    // Nor the one kept for a confirmation link's tab.
    expect(window.localStorage.getItem("switch.inviteAwaitingConfirmation")).toBeNull();
  });

  it("stays signed in, saying so, when signing out fails", async () => {
    // An invitation to follow, so the screen is the one before a workspace.
    storePendingInvite("abc");
    mockFetch({
      ...signedInAs("org_admin"),
      "/auth/logout": [502, { detail: "Bad Gateway" }],
    });
    renderAt("/");
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(await screen.findByText("Couldn't sign out: Bad Gateway")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Sign in to Switch Rooms" })).toBeNull();
    // Still signed in, so still on the way to the invitation.
    expect(window.sessionStorage.getItem("switch.pendingInvite")).toBe("abc");
  });

  it("says so when the session cannot be read, instead of showing sign-in", async () => {
    mockFetch({ "/auth/session": [500, { detail: "database unavailable" }] });
    renderAt("/agents");
    expect(
      await screen.findByText(/Could not load your session: database unavailable/),
    ).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Sign in to Switch Rooms" })).toBeNull();
  });

  it("says so when the deployment's flags cannot be read, rather than hiding pages", async () => {
    mockFetch({
      ...signedInAs("member"),
      "/feature-flags": [500, { detail: "flags unavailable" }],
    });
    renderAt("/agents");
    expect(await screen.findByText(/Could not load your session: flags unavailable/)).toBeTruthy();
  });

  it("says so when the workspace cannot be read, rather than treating everyone as a member", async () => {
    mockFetch({
      ...signedInAs("workspace_admin"),
      "/tenants/current": [500, { detail: "workspace unavailable" }],
    });
    renderAt("/agents");
    expect(
      await screen.findByText(/Could not load your session: workspace unavailable/),
    ).toBeTruthy();
  });

  it("says there is no page at an address that is none", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/no-such-page");
    expect(await screen.findByText("There's no page here")).toBeTruthy();
  });

  it("says a page is not turned on, and tells the operator how", async () => {
    mockFetch(signedInAs("operator"));
    renderAt("/settings/devices");
    expect(await screen.findByText("Not turned on")).toBeTruthy();
    expect(screen.getByText("Agent management isn't turned on here.")).toBeTruthy();
    expect(
      screen.getByText("An operator turns it on by adding agent_management to FEATURE_FLAGS_ENABLED."),
    ).toBeTruthy();
  });

  it("does not tell anyone but the operator how to turn a page on", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/settings/devices");
    expect(await screen.findByText("Not turned on")).toBeTruthy();
    expect(screen.queryByText(/FEATURE_FLAGS_ENABLED/)).toBeNull();
  });

  it("stays signed in, saying so, when signing out of every device from the menu fails", async () => {
    mockFetch({
      ...signedInAs("member"),
      "/auth/sessions/revoke": [500, { detail: "Internal Server Error" }],
    });
    renderAt("/agents");
    fireEvent.click(await screen.findByRole("button", { name: "Account menu" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Sign out of all devices" }));
    expect(
      await screen.findByText("Couldn't sign out of every device: Internal Server Error"),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Account menu" })).toBeTruthy();
  });
});

describe("signing up", () => {
  // Chats loads the chat UI on first opening, and compiling that module graph
  // cold takes seconds under a busy full run: done here, it is cached before
  // the test's own clock starts, and the test still goes through the lazy load.
  beforeAll(() => import("./pages/chats/ChatsPage"), 60_000);

  /** A server under open sign-up: signed out until the account is made, in
   * no workspace until it makes one, then in it. Every other request answers
   * as an empty new workspace would. */
  function openSignUp(flags: FeatureFlagKey[] = []) {
    let state: "signed_out" | "no_workspace" | "ready" = "signed_out";
    let surveyAnswers: unknown = null;
    let acceptedVersion: string | null = null;
    const made: TenantMembership = { ...acme, id: "t9", slug: "adas-lab", name: "Ada's Lab" };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input).replace(/^\/gateway/, "").split("?")[0];
        const method = init?.method ?? "GET";
        const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
        if (path === "/auth/config")
          return json(200, { ...authConfig, oidc_enabled: false, web_signup_enabled: true });
        if (path === "/auth/signup" && method === "POST") {
          state = "no_workspace";
          return json(201, { id: "u1", name: "Ada", email: "ada@example.com", role: "user" });
        }
        if (path === "/organizations" && method === "POST") {
          if (state !== "no_workspace") return json(401, { detail: "Not authenticated" });
          state = "ready";
          return json(201, { organization: { id: "o1", slug: "adas-lab", name: "Ada's Lab" }, workspace: made });
        }
        if (path === "/auth/session")
          return state === "signed_out"
            ? json(401, { detail: "Not authenticated" })
            : json(
                200,
                state === "ready"
                  ? session({ state: "ready", tenant: made, tenants: [made] })
                  : session({}),
              );
        if (path === "/feature-flags")
          return json(200, { flags: flags.map((key) => ({ key, enabled: true })) });
        if (path === "/auth/me/team-survey") {
          if (method === "PUT") surveyAnswers = JSON.parse(String(init?.body));
          return json(200, { choices: surveyChoices, answers: surveyAnswers, answered_at: null, asked: state === "ready" });
        }
        if (path === "/license") return json(200, { version: "v1", text: "Software: Agent Switch" });
        if (path === "/auth/me/license") {
          if (method === "PUT") acceptedVersion = JSON.parse(String(init?.body)).version;
          return json(200, { version: "v1", accepted_version: acceptedVersion, accepted_at: null });
        }
        if (path === "/tenants/current")
          return json(200, { ...made, administers: true, can_delete: false, can_manage_data_protection: false });
        if (path === "/chats") return json(200, { chats: [] });
        if (["/agents", "/rooms", "/organizations"].includes(path)) return json(200, []);
        return json(404, { detail: `unmocked ${path}` });
      }),
    );
  }

  const surveyChoices = {
    company_size: ["1-10", "11-50"],
    role: ["Platform / DevOps", "Other"],
    use_cases: ["Internal tools", "Other"],
  };

  /** Signs up, accepts the license where the dashboard onboards people, and
   * names the organization, which goes on to the page creating it lands on. */
  async function signUpWithOrganization({ license }: { license: boolean }) {
    fireEvent.click(await screen.findByRole("button", { name: "Sign up" }));
    fireEvent.change(screen.getByLabelText("First name"), { target: { value: "Ada" } });
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "ada@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.change(await screen.findByLabelText("Password"), { target: { value: "a long password" } });
    fireEvent.click(screen.getByRole("button", { name: "Create account" }));
    if (license) {
      // The license straight after the account, before any organization.
      expect(await screen.findByRole("heading", { name: "Review the license" })).toBeTruthy();
      expect(screen.getByText("License").closest("li")?.getAttribute("aria-current")).toBe("step");
      expect(await screen.findByText("Software: Agent Switch")).toBeTruthy();
      expect(screen.queryByLabelText("Organization name")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "I have reviewed and accept the license" }));
    }
    fireEvent.change(await screen.findByLabelText("Organization name"), { target: { value: "Ada's Lab" } });
    if (license)
      expect(screen.getByText("Organization").closest("li")?.getAttribute("aria-current")).toBe("step");
    fireEvent.click(screen.getByRole("button", { name: "Create organization" }));
    // Made in place: the session is read again and the page goes on, with no reload.
    await waitFor(() => expect(screen.queryByLabelText("Organization name")).toBeNull());
  }

  it("asks for the license, then the organization, then about the team, where the dashboard onboards people", async () => {
    openSignUp(["hosted_agents"]);
    renderAt("/");
    await signUpWithOrganization({ license: true });

    expect(await screen.findByRole("heading", { name: "Tell us about your team" })).toBeTruthy();
    expect(screen.getByText("Team").closest("li")?.getAttribute("aria-current")).toBe("step");
    const next = screen.getByRole("button", { name: "Next" }) as HTMLButtonElement;
    expect(next.disabled).toBe(true);
    fireEvent.click(within(screen.getByRole("radiogroup", { name: "Company size" })).getByRole("radio", { name: "11-50" }));
    fireEvent.click(within(screen.getByRole("radiogroup", { name: "Your role" })).getByRole("radio", { name: "Other" }));
    fireEvent.click(next);
    fireEvent.click(await screen.findByRole("checkbox", { name: "Internal tools" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    // The whole sign-up runs in this one test, so a busy full run gets longer.
    await waitFor(() => expect(screen.getByTestId("location").textContent).toBe("/overview"), {
      timeout: 5_000,
    });
    expect(await screen.findByRole("navigation", { name: "Main" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Review the license" })).toBeNull();
  }, 20_000);

  it("opens Chats in the new workspace", async () => {
    openSignUp();
    renderAt("/");
    await signUpWithOrganization({ license: false });

    await landsOn("/overview");
    const rail = await screen.findByRole("navigation", { name: "Main" });
    fireEvent.click(within(rail).getByRole("link", { name: "Chats" }));
    await landsOn("/chats");
    // The chat UI is loaded when Chats first opens.
    expect(await screen.findByText("No agents to chat with yet.")).toBeTruthy();
    expect(screen.queryByText("Loading your chats…")).toBeNull();
    expect(screen.getAllByText("Ada's Lab").length).toBeGreaterThan(0);
  });
});

describe("deleting the workspace", () => {
  it("is offered where the server says the caller may delete it", async () => {
    mockFetch(signedInAs("workspace_admin", { canDelete: true }));
    renderAt("/settings/general");
    expect(await screen.findByRole("button", { name: "Delete workspace" })).toBeTruthy();
  });

  it("is not offered to an admin the server will not let delete it, such as an org admin", async () => {
    mockFetch(signedInAs("org_admin", { canDelete: false }));
    renderAt("/settings/general");
    expect(await screen.findByRole("heading", { name: "General" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Delete workspace" })).toBeNull();
  });
});

describe("the layout", () => {

  it("opens on Home", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/");
    await landsOn("/overview");
  });

  it("shows a member the rail, with rooms listed in Chats", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/overview");
    expect(await railLabels()).toEqual([
      "Home",
      "Chats",
      "Agents",
      "Rooms",
      "Templates",
      "Connectors",
      "Resources",
      "Settings",
    ]);
  });

  it.each([
    ["/rooms/new", "/rooms?new=room"],
    ["/rooms/groups", "/settings/room-groups"],
  ])("sends %s, no page of its own, to %s", async (from, to) => {
    mockFetch(signedInAs("member"));
    renderAt(from);
    await landsOn(to);
  });

  it("shows the Settings cog without a label, and every other item with one", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/overview");
    const rail = await screen.findByRole("navigation", { name: "Main" });
    expect(within(rail).getByRole("link", { name: "Settings" }).textContent).toBe("");
    expect(within(rail).getByRole("link", { name: "Home" }).textContent).toBe("Home");
  });

  it("puts Connectors on the rail, and nothing more for the operator", async () => {
    mockFetch(signedInAs("operator"));
    renderAt("/overview");
    const labels = await railLabels();
    expect(labels).toContain("Connectors");
    expect(labels.at(-1)).toBe("Settings");
    expect(labels).not.toContain("Platform");
  });

  it("moves today's pages, keeping the query and fragment", async () => {
    const moves: [string, string][] = [
      ["/registration-keys", "/settings/general"],
      ["/settings/api-keys", "/settings/general"],
      ["/settings/room-graph", "/settings/general"],
      ["/rooms/graph", "/settings/general"],
      ["/collaborations?bridge=b1#teams", "/settings/messaging-apps?bridge=b1#teams"],
      ["/workspace", "/settings/users"],
      ["/workspace/private-channel-rooms", "/settings/general/private-channel-rooms"],
      ["/resources/templates/tpl-1", "/templates/tpl-1"],
      ["/resources?tab=templates&q=ci#top", "/templates?q=ci#top"],
    ];
    for (const [from, to] of moves) {
      mockFetch(signedInAs("workspace_admin"));
      renderAt(from);
      await landsOn(to);
      cleanup();
    }
  });

  it("opens the review of Public rooms on private channels inside Settings, leading back to General", async () => {
    mockFetch(signedInAs("workspace_admin"));
    renderAt("/settings/general/private-channel-rooms");
    expect(await menuLabels("Settings")).toContain("General");
    const menu = screen.getByRole("navigation", { name: "Settings" });
    expect(within(menu).getByRole("link", { name: "General" }).className).toContain("Mui-selected");
    fireEvent.click(await screen.findByRole("button", { name: "General" }));
    await landsOn("/settings/general");
  });

  it("sends the operator's old pages, and Platform's, to Organization settings", async () => {
    for (const [from, to] of [
      ["/operator/workspaces", "/settings/org/workspaces"],
      ["/users", "/settings/org/users"],
      ["/platform", "/settings/org/workspaces"],
      ["/platform/workspaces", "/settings/org/workspaces"],
      ["/platform/users", "/settings/org/users"],
      ["/platform/connectors", "/settings/org/connector-apps"],
    ]) {
      mockFetch(signedInAs("operator"));
      renderAt(from);
      await landsOn(to);
      cleanup();
    }
  });

  it("marks the rail item a page belongs to as the current one", async () => {
    mockFetch(signedInAs("workspace_admin"));
    renderAt("/usage");
    const rail = await screen.findByRole("navigation", { name: "Main" });
    await waitFor(() =>
      expect(within(rail).getByRole("link", { name: "Settings" }).getAttribute("aria-current")).toBe("page"),
    );
    expect(within(rail).getByRole("link", { name: "Home" }).getAttribute("aria-current")).toBeNull();
  });

  it("keeps Templates out of Resources", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/resources");
    expect(await screen.findByRole("tab", { name: "References" })).toBeTruthy();
    expect(screen.queryByRole("tab", { name: "Templates" })).toBeNull();
  });

  describe("workspace settings", () => {
    it("is titled Settings across the area, with its own pages headed This workspace", async () => {
      mockFetch(signedInAs("member"));
      renderAt("/settings/general");
      expect(await screen.findByRole("heading", { level: 1, name: "Settings" })).toBeTruthy();
      const menu = await screen.findByRole("navigation", { name: "Settings" });
      expect(within(menu).getByText("This workspace")).toBeTruthy();
    });

    it("marks the way into Organization settings with a chevron, not text", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/general");
      const menu = await screen.findByRole("navigation", { name: "Settings" });
      const across = within(menu).getByRole("link", { name: "Organization settings" });
      expect(across.getAttribute("href")).toBe("/settings/org");
      expect(across.querySelector("svg")).not.toBeNull();
    });

    it("shows a member the pages they may open, with nothing an admin's", async () => {
      mockFetch(signedInAs("member"));
      renderAt("/settings/general");
      expect(await menuLabels("Settings")).toEqual([
        "General",
        "Messaging apps",
        "Connectors",
        "Users",
        "Room groups",
        "Guardrails",
        "Your account",
      ]);
    });

    it("gives a workspace admin AI providers and Devices where agents are managed", async () => {
      mockFetch(signedInAs("workspace_admin", { flags: ["agent_management"] }));
      renderAt("/settings/general");
      expect(await menuLabels("Settings")).toEqual([
        "General",
        "Messaging apps",
        "AI providers",
        "Connectors",
        "Devices",
        "Users",
        "Room groups",
        "Guardrails",
        "Message routing",
        "Your account",
      ]);
    });

    it("leads an organization admin on to Organization settings", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/general");
      expect(await menuLabels("Settings")).toContain("Organization settings");
    });

    it("sets Your account, and the way to Organization settings, each in a group of its own", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/general");
      const menu = await screen.findByRole("navigation", { name: "Settings" });
      const groups = within(menu)
        .getAllByRole("list")
        .map((list) => within(list).getAllByRole("link").map((link) => link.textContent));
      expect(groups.slice(1)).toEqual([["Your account"], ["Organization settings"]]);
      expect(groups[0]).not.toContain("Your account");
      expect(within(menu).getAllByRole("separator")).toHaveLength(2);
    });

    it("gives a member's Your account its own group too, with no way to the organization", async () => {
      mockFetch(signedInAs("member"));
      renderAt("/settings/general");
      const menu = await screen.findByRole("navigation", { name: "Settings" });
      const lists = within(menu).getAllByRole("list");
      expect(within(lists[lists.length - 1]).getAllByRole("link").map((l) => l.textContent)).toEqual([
        "Your account",
      ]);
      expect(within(menu).getAllByRole("separator")).toHaveLength(1);
    });

    it("sends Usage & budget, which is off, to the area", async () => {
      mockFetch(signedInAs("workspace_admin"));
      renderAt("/usage");
      await landsOn("/settings/general");
      expect(await menuLabels("Settings")).not.toContain("Usage & budget");
    });

    it("refuses a settings page named in the URL, and says why", async () => {
      mockFetch(signedInAs("member"));
      renderAt("/settings/general/private-channel-rooms");
      expect(await screen.findByText("Only this workspace's admins can open this page.")).toBeTruthy();
    });

    it("opens on the page last used there", async () => {
      window.localStorage.setItem("switch.settings.lastPage.workspace", "/settings/guardrails");
      mockFetch(signedInAs("member"));
      renderAt("/settings");
      await landsOn("/settings/guardrails");
    });

    it("opens on General when the page last used there may no longer be opened", async () => {
      window.localStorage.setItem("switch.settings.lastPage.workspace", "/usage");
      mockFetch(signedInAs("member"));
      renderAt("/settings");
      await landsOn("/settings/general");
    });

    it("remembers the page someone opens", async () => {
      mockFetch(signedInAs("member"));
      renderAt("/settings/users");
      await screen.findByRole("navigation", { name: "Settings" });
      await waitFor(() =>
        expect(window.localStorage.getItem("switch.settings.lastPage.workspace")).toBe(
          "/settings/users",
        ),
      );
    });

    it("carries a settings page across a workspace switch", async () => {
      window.sessionStorage.setItem("switch.settings.afterSwitch", "/settings/guardrails");
      mockFetch(signedInAs("member"));
      renderAt("/settings");
      await landsOn("/settings/guardrails");
      expect(window.sessionStorage.getItem("switch.settings.afterSwitch")).toBeNull();
    });

    it("carries an organization settings page across to an organization admin", async () => {
      window.sessionStorage.setItem("switch.settings.afterSwitch", "/settings/org/users");
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings");
      await landsOn("/settings/org/users");
    });

    it("lands on General after a switch to a workspace where the page may not be opened", async () => {
      window.sessionStorage.setItem("switch.settings.afterSwitch", "/settings/org/users");
      mockFetch(signedInAs("member"));
      renderAt("/settings");
      await landsOn("/settings/general");
    });
  });

  describe("organization settings", () => {
    it("is titled Organization settings, with no heading over its menu", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/org/general");
      expect(
        await screen.findByRole("heading", { level: 1, name: "Organization settings" }),
      ).toBeTruthy();
      const menu = await screen.findByRole("navigation", { name: "Organization settings" });
      expect(within(menu).queryByText("This workspace")).toBeNull();
      expect(within(menu).queryByText("Organization settings")).toBeNull();
    });

    it("lets an organization admin in, on General", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/organization");
      await landsOn("/settings/org/general");
      expect(await menuLabels("Organization settings")).toEqual([
        "General",
        "Workspaces",
        "Users",
        "Connectors",
        "Guardrails",
        "Audit log",
        "Plans & billing",
      ]);
    });

    it("shows an organization admin the Free Beta on Plans & billing", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/org/billing");
      const panel = await screen.findByRole("region", { name: "Switch and your agents, always on." });
      expect(within(panel).getByText("Free Beta for Switch Cloud")).toBeTruthy();
      expect(within(panel).getAllByRole("listitem").map((row) => row.textContent)).toEqual([
        "Your Switch, hosted and kept up to date",
        "A cloud device for your agents, running 24/7",
        "Unlimited rooms",
        "Free until 9 Mar 2027",
        "Rather host it yourself? Switch is open source",
      ]);
    });

    it("lists Devices where the server runs agent management", async () => {
      mockFetch(signedInAs("org_admin", { flags: ["agent_management"] }));
      renderAt("/settings/org/general");
      expect(await menuLabels("Organization settings")).toContain("Devices");
    });

    it("lets the operator in, to restore an organization's admin and set up connector apps, and no further", async () => {
      mockFetch(signedInAs("operator"));
      renderAt("/settings/org/users");
      expect(await menuLabels("Organization settings")).toEqual([
        "General",
        "Workspaces",
        "Users",
        "Connector apps",
      ]);
      cleanup();

      mockFetch(signedInAs("operator"));
      renderAt("/settings/org/audit-log");
      expect(await screen.findByText("Only the organization's admins can open this page.")).toBeTruthy();
    });

    it("keeps workspace admins and members out, showing no menu", async () => {
      for (const role of ["workspace_admin", "member"] as const) {
        mockFetch(signedInAs(role));
        renderAt("/settings/org/users");
        expect(
          await screen.findByText("Only the organization's admins can open this page."),
        ).toBeTruthy();
        expect(screen.queryByRole("navigation", { name: "Organization settings" })).toBeNull();
        cleanup();
      }
    });

    it("is not offered to a workspace admin", async () => {
      mockFetch(signedInAs("workspace_admin"));
      renderAt("/settings/general");
      expect(await menuLabels("Settings")).not.toContain("Organization settings");
    });
  });

  describe("connector apps", () => {
    it("lists Connector apps, after Connectors, for an admin who may set them up", async () => {
      mockFetch({
        ...signedInAs("org_admin", { canManageConnectorApps: true }),
        "/connector-apps": [200, { public_url: "https://switch.example.test", apps: [] }],
      });
      renderAt("/settings/org/connector-apps");
      const labels = await menuLabels("Organization settings");
      expect(labels.indexOf("Connector apps")).toBe(labels.indexOf("Connectors") + 1);
      expect(await screen.findByRole("heading", { name: "Connector apps" })).toBeTruthy();
    });

    it("opens from a workspace in no organization for whoever may set them up", async () => {
      const routes = {
        ...signedInAs("operator", { inOrganization: false }),
        "/connector-apps": [200, { public_url: "https://switch.example.test", apps: [] }],
      } satisfies Routes;
      mockFetch(routes);
      renderAt("/settings/general");
      expect(await menuLabels("Settings")).toContain("Organization settings");
      cleanup();

      mockFetch(routes);
      renderAt("/settings/org");
      await landsOn("/settings/org/connector-apps");
      expect(await menuLabels("Organization settings")).toEqual(["Connector apps"]);
      expect(await screen.findByRole("heading", { name: "Connector apps" })).toBeTruthy();
      cleanup();

      mockFetch(routes);
      renderAt("/settings/org/general");
      expect(await screen.findByText("This workspace belongs to no organization.")).toBeTruthy();
    });

    it("keeps Organization settings shut, outside an organization, to anyone who may not", async () => {
      mockFetch(signedInAs("member", { inOrganization: false }));
      renderAt("/settings/org/connector-apps");
      expect(await screen.findByText("This workspace belongs to no organization.")).toBeTruthy();
      expect(screen.queryByRole("navigation", { name: "Organization settings" })).toBeNull();
    });

    it("neither lists nor opens it for an admin who may not", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/org/connector-apps");
      expect(
        await screen.findByText(
          "Only whoever runs Switch, or an admin of its only organization, can open this page.",
        ),
      ).toBeTruthy();
      cleanup();

      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/org/general");
      expect(await menuLabels("Organization settings")).not.toContain("Connector apps");
    });
  });

  describe("the top bar", () => {
    async function openSwitcher() {
      fireEvent.click(await screen.findByRole("button", { name: "Acme Group" }));
      return screen.findByRole("menu", { name: "Workspaces" });
    }

    it("names the organization alone, and not the page, where its one workspace goes by it", async () => {
      mockFetch(signedInAs("member"));
      renderAt("/agents");
      const crumb = await screen.findByRole("button", { name: "Acme Group" });
      expect(crumb.parentElement!.textContent).toBe("Acme Group");
    });

    it("names the organization and the workspace where it has several here", async () => {
      mockFetch(signedInAs("org_admin", { tenants: [design, beta] }));
      renderAt("/agents");
      fireEvent.click(await screen.findByRole("button", { name: /Acme Group\s*\/\s*Acme/ }));
      const menu = await screen.findByRole("menu", { name: "Workspaces" });
      // A heading over its workspaces, and Beta Holdings's one as a row of its own.
      expect(within(menu).getAllByText("Acme Group")).toHaveLength(1);
      expect(within(menu).getByRole("menuitem", { current: true }).textContent).toContain("Acme");
      expect(within(menu).getByText("Design")).toBeTruthy();
      expect(within(menu).getAllByText("Beta Holdings")).toHaveLength(1);
    });

    it("opens what the Free Beta offers from its pill, and closes it again", async () => {
      mockFetch(signedInAs("member"));
      renderAt("/rooms");
      fireEvent.click(await screen.findByRole("button", { name: "Free Beta" }));
      const dialog = await screen.findByRole("dialog", { name: "Switch and your agents, always on." });
      expect(within(dialog).getByText("Free until 9 Mar 2027")).toBeTruthy();
      fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    });

    it("leads with the product badge, which offers Switch Trust in a new tab", async () => {
      mockFetch(signedInAs("member"));
      renderAt("/rooms");
      const badge = await screen.findByRole("button", { name: "Rooms" });
      expect(badge.getAttribute("aria-expanded")).toBe("false");
      fireEvent.click(badge);
      const menu = await screen.findByRole("menu", { name: "Switch product" });
      expect(badge.getAttribute("aria-expanded")).toBe("true");
      const rooms = within(menu).getByRole("menuitemradio", { name: /^Rooms/ });
      const trust = within(menu).getByRole("menuitemradio", { name: /^Trust/ });
      expect(rooms.getAttribute("aria-checked")).toBe("true");
      expect(trust.getAttribute("aria-checked")).toBe("false");
      expect(trust.getAttribute("href")).toBe("https://app.switchagents.ai");
      expect(trust.getAttribute("target")).toBe("_blank");
      fireEvent.click(rooms);
      await waitFor(() => expect(screen.queryByRole("menu", { name: "Switch product" })).toBeNull());
    });

    it("offers the Switch Trust the server pairs with", async () => {
      const routes = signedInAs("member");
      const [status, body] = routes["/auth/session"];
      routes["/auth/session"] = [status, { ...(body as object), trust_url: "https://trust.example.test" }];
      mockFetch(routes);
      renderAt("/rooms");
      fireEvent.click(await screen.findByRole("button", { name: "Rooms" }));
      const menu = await screen.findByRole("menu", { name: "Switch product" });
      const trust = within(menu).getByRole("menuitemradio", { name: /^Trust/ });
      expect(trust.getAttribute("href")).toBe("https://trust.example.test");
    });

    it("names only the workspace where it belongs to no organization", async () => {
      mockFetch(signedInAs("member", { inOrganization: false }));
      renderAt("/agents");
      const crumb = await screen.findByRole("button", { name: "Acme" });
      expect(crumb.getAttribute("aria-haspopup")).toBe("menu");
    });

    it("lists the workspaces by organization, with their users and agents", async () => {
      mockFetch(signedInAs("member", { tenants: [beta] }));
      renderAt("/agents");
      const menu = await openSwitcher();
      // Each organization has one workspace here: one row, named for it, with
      // the workspace's own name beside its counts, and no heading repeating it.
      expect(within(menu).getAllByText("Acme Group")).toHaveLength(1);
      expect(within(menu).getAllByText("Beta Holdings")).toHaveLength(1);
      expect(await within(menu).findByText("Acme · 3 users · 2 agents")).toBeTruthy();
      expect(within(menu).getByText("Beta Co · 1 user · 0 agents")).toBeTruthy();
      const current = within(menu).getByRole("menuitem", { current: true });
      expect(current.textContent).toContain("Acme Group");
    });

    it("names the organization of a workspace the operator entered on the operator flag alone", async () => {
      const entered: TenantMembership = {
        id: "t9",
        slug: "gamma",
        name: "Gamma",
        role: "admin",
        organization_role: null,
        organization_id: "o9",
        archived_at: null,
      };
      const operator = signedInAs("operator", { tenants: [beta] });
      mockFetch({
        ...operator,
        "/auth/session": [
          200,
          session({
            state: "ready",
            tenant: entered,
            tenants: [acme, beta],
            user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: true },
          }),
        ],
        "/tenants/current": [
          200,
          { ...entered, administers: true, can_delete: false, can_manage_data_protection: false },
        ],
        "/organizations/current": [
          200,
          {
            id: "o9",
            slug: "gamma-corp",
            name: "Gamma Corp",
            role: null,
            members_from_directory: false,
            directory_takes_changes: false,
            administers: false,
            can_manage_members: false,
          },
        ],
      });
      renderAt("/agents");
      fireEvent.click(await screen.findByRole("button", { name: "Gamma Corp" }));
      const menu = await screen.findByRole("menu", { name: "Workspaces" });
      for (const heading of ["Acme Group", "Beta Holdings", "Gamma Corp"]) {
        expect(within(menu).getByText(heading)).toBeTruthy();
      }
      expect(within(menu).getByRole("menuitem", { current: true }).textContent).toContain("Gamma");
    });

    it("says so when the counts cannot be read, and still lists the workspaces", async () => {
      mockFetch({
        ...signedInAs("member", { tenants: [beta] }),
        "/tenants/counts": [500, { detail: "counts unavailable" }],
      });
      renderAt("/agents");
      const menu = await openSwitcher();
      expect(
        await within(menu).findByText(/Could not load how many users and agents.*counts unavailable/),
      ).toBeTruthy();
      expect(within(menu).getByText("Beta Co")).toBeTruthy();
    });

    it.each([
      ["a list, staying on it", "/agents", "/agents"],
      ["one room, going to the landing page", "/rooms/r1", "/"],
    ])("switches to the workspace chosen from %s", async (_, from, to) => {
      const assign = vi.fn();
      const originalLocation = window.location;
      Object.defineProperty(window, "location", {
        configurable: true,
        writable: true,
        value: { ...originalLocation, assign, pathname: from },
      });
      try {
        mockFetch({
          ...signedInAs("member", { tenants: [beta] }),
          "/tenants/t2/switch": [200, { ok: true }],
        });
        renderAt("/agents");
        const menu = await openSwitcher();
        fireEvent.click(within(menu).getByText("Beta Holdings"));
        await waitFor(() => expect(assign).toHaveBeenCalledWith(to));
        expect(
          vi.mocked(fetch).mock.calls.some(([input]) => String(input).endsWith("/tenants/t2/switch")),
        ).toBe(true);
      } finally {
        Object.defineProperty(window, "location", {
          configurable: true,
          writable: true,
          value: originalLocation,
        });
      }
    });

    it("lets a workspace admin or an organization admin invite people", async () => {
      for (const role of ["workspace_admin", "org_admin"] as const) {
        mockFetch(signedInAs(role));
        renderAt("/agents");
        const menu = await openSwitcher();
        fireEvent.click(within(menu).getByRole("menuitem", { name: "Invite people to Acme" }));
        expect(await screen.findByRole("dialog", { name: "Invite users to Acme" })).toBeTruthy();
        cleanup();
      }
    });

    it("does not offer a member to invite people", async () => {
      mockFetch(signedInAs("member"));
      renderAt("/agents");
      const menu = await openSwitcher();
      expect(within(menu).queryByRole("menuitem", { name: /Invite people/ })).toBeNull();
    });

    it("opens Contact support from the help button on Switch Cloud", async () => {
      // The Free Beta opens by itself the first time; it has, here.
      localStorage.setItem(freeBetaShownKey("u1", "t1"), new Date().toISOString());
      mockFetch(signedInAs("member", { flags: ["switch_cloud"] }));
      renderAt("/agents");
      const help = await screen.findByRole("button", { name: "Contact support" });
      expect(screen.queryByRole("link", { name: "Help" })).toBeNull();
      // The docs stay a click away.
      expect(screen.getByRole("link", { name: "Documentation" })).toBeTruthy();
      fireEvent.click(help);
      const dialog = await screen.findByRole("dialog", { name: "Contact support" });
      expect(within(dialog).getByDisplayValue("Ada <ada@example.com>")).toBeTruthy();
    });

    it("links to help and the docs, and claims nothing about the system's health", async () => {
      mockFetch(signedInAs("member"));
      renderAt("/agents");
      const help = await screen.findByRole("link", { name: "Help" });
      expect(help.getAttribute("href")).toBe(
        "https://docs.switchagents.ai/switch-rooms/resources/troubleshooting",
      );
      const docs = screen.getByRole("link", { name: "Documentation" });
      expect(docs.getAttribute("href")).toBe(
        "https://docs.switchagents.ai/switch-rooms/getting-started",
      );
      // Glyphs alone: the names are for assistive technology and the tooltip.
      expect(help.textContent).toBe("");
      expect(docs.textContent).toBe("");
      expect(screen.queryByText("System healthy")).toBeNull();
    });
  });

  describe("the account menu", () => {
    it("leads to your account, where the password changes, and leaves switching workspace to the top bar", async () => {
      mockFetch(signedInAs("member", { tenants: [beta] }));
      renderAt("/agents");
      fireEvent.click(await screen.findByRole("button", { name: "Account menu" }));
      const account = await screen.findByRole("menuitem", { name: "Your account" });
      expect(account.getAttribute("href")).toBe("/settings/account");
      expect(screen.queryByText("Switch to Beta Co")).toBeNull();
      expect(screen.queryByRole("menuitem", { name: "Change password" })).toBeNull();
      expect(screen.getByRole("menuitem", { name: "Sign out" })).toBeTruthy();
    });

    it("does not offer to create an organization to someone who already belongs to one", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/agents");
      fireEvent.click(await screen.findByRole("button", { name: "Account menu" }));
      await screen.findByRole("menuitem", { name: "Your account" });
      expect(screen.queryByRole("menuitem", { name: "Create organization" })).toBeNull();
    });

    it("offers to create an organization to someone whose workspace has none", async () => {
      mockFetch(signedInAs("member", { inOrganization: false }));
      renderAt("/agents");
      fireEvent.click(await screen.findByRole("button", { name: "Account menu" }));
      expect(await screen.findByRole("menuitem", { name: "Create organization" })).toBeTruthy();
    });

    it("offers to create an organization to a member of one in the shared account, when the server allows it", async () => {
      const routes = signedInAs("member");
      const [, answered] = routes["/auth/session"];
      routes["/auth/session"] = [200, { ...(answered as Session), organizations_in_directory: true }];
      mockFetch(routes);
      renderAt("/agents");
      fireEvent.click(await screen.findByRole("button", { name: "Account menu" }));
      expect(await screen.findByRole("menuitem", { name: "Create organization" })).toBeTruthy();
    });
  });

  describe("in organization settings", () => {
    it("hides the rail and leads back to the workspace settings page that was open", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/org/general");
      const back = await screen.findByRole("link", { name: "Back to workspace" });
      expect(back.getAttribute("href")).toBe("/settings");
      expect(screen.queryByRole("navigation", { name: "Main" })).toBeNull();
      expect(screen.queryByRole("button", { name: /Acme Group/ })).toBeNull();
    });

    it("comes back out on the workspace settings page it was entered from", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/guardrails");
      fireEvent.click(await screen.findByRole("link", { name: "Organization settings" }));
      await landsOn("/settings/org/general");
      fireEvent.click(await screen.findByRole("link", { name: "Back to workspace" }));
      await landsOn("/settings/guardrails");
    });

    it("shows someone it refuses, or a page that is not there, in the workspace's own chrome", async () => {
      for (const [role, path] of [
        ["member", "/settings/org"],
        ["workspace_admin", "/settings/org/users"],
        ["org_admin", "/settings/org/no-such-page"],
      ] as const) {
        mockFetch(signedInAs(role));
        renderAt(path);
        expect(await screen.findByRole("navigation", { name: "Main" })).toBeTruthy();
        expect(await screen.findByRole("button", { name: "Acme Group" })).toBeTruthy();
        expect(screen.queryByRole("link", { name: "Back to workspace" })).toBeNull();
        expect(screen.queryByText("Organization settings")).toBeNull();
        cleanup();
      }
    });

    it("leads back to the page it was entered from, however far into it someone went", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/general");
      fireEvent.click(await screen.findByRole("link", { name: "Organization settings" }));
      await landsOn("/settings/org/general");
      const menu = await screen.findByRole("navigation", { name: "Organization settings" });
      fireEvent.click(within(menu).getByRole("link", { name: "Users" }));
      await landsOn("/settings/org/users");

      const back = await screen.findByRole("link", { name: "Back to workspace" });
      expect(back.getAttribute("href")).toBe("/settings/general");
      fireEvent.click(back);
      await landsOn("/settings/general");
      expect(await screen.findByRole("navigation", { name: "Main" })).toBeTruthy();
    });

    it("keeps the rail everywhere else in settings", async () => {
      mockFetch(signedInAs("org_admin"));
      renderAt("/settings/general");
      expect(await screen.findByRole("navigation", { name: "Main" })).toBeTruthy();
    });
  });

});

describe("the Free Beta on Switch Cloud", () => {
  const TITLE = "Switch and your agents, always on.";

  // Whether to send someone to Get started is asked once per tab.
  beforeEach(() => forgetGetStartedVisit("u1", "t1"));

  /** Signed in to Acme on Switch Cloud with cloud devices, holding `agents`;
   * `seen` is what the session says of the Free Beta. */
  function onCloud({ agents, seen }: { agents: unknown[]; seen: boolean }): Routes {
    const routes = signedInAs("member", { flags: ["switch_cloud", "hosted_agents", "agent_management"] });
    const [status, body] = routes["/auth/session"];
    return {
      ...routes,
      "/auth/session": [status, { ...(body as Session), free_beta_seen: seen }],
      "/auth/me/team-survey": [200, { choices: [], answers: null, answered_at: null, asked: false }],
      "/hosted-machines": [200, { available: true, machines: [] }],
      "/management/agents": [200, agents],
      "/auth/me/free-beta-seen": [200, { free_beta_seen: true }],
    };
  }

  /** `landsOn`, given time for the lazily loaded gate and pages a first run fetches. */
  async function arrivesAt(path: string) {
    await waitFor(() => expect(screen.getByTestId("location").textContent).toBe(path), { timeout: 5_000 });
  }

  function recordings(): number {
    return vi
      .mocked(fetch)
      .mock.calls.filter(
        ([input, init]) => String(input).endsWith("/auth/me/free-beta-seen") && init?.method === "PUT",
      ).length;
  }

  it("stays open on arriving at / for someone who already has agents, as the page moves on to /overview", async () => {
    mockFetch(onCloud({ agents: [{ agent_id: "a1", name: "Helper" }], seen: false }));
    renderAt("/");
    await arrivesAt("/overview");
    const dialog = await screen.findByRole("dialog", { name: TITLE });
    await waitFor(() => expect(recordings()).toBe(1));
    expect(screen.getByRole("dialog", { name: TITLE })).toBe(dialog);
    expect(localStorage.getItem("switch.get-started.sent:u1:t1")).not.toBeNull();
  });

  it("does not open over Get started for someone sent there with no agents yet", async () => {
    mockFetch(onCloud({ agents: [], seen: false }));
    renderAt("/");
    await arrivesAt("/get-started");
    expect(screen.queryByRole("dialog", { name: TITLE })).toBeNull();
    expect(recordings()).toBe(0);
  });

  it("lets someone sent to Get started finish later, on a test server", async () => {
    mockFetch({
      ...onCloud({ agents: [], seen: false }),
      "/auth/config": [200, { ...authConfig, test_account_reset_enabled: true }],
    });
    renderAt("/");
    await arrivesAt("/get-started");
    fireEvent.click(await screen.findByRole("button", { name: "Finish later" }, { timeout: 5_000 }));
    await arrivesAt("/overview");
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.getByTestId("location").textContent).toBe("/overview");
  }, 15_000);

  it("stays shut once the server says it was seen", async () => {
    mockFetch(onCloud({ agents: [{ agent_id: "a1", name: "Helper" }], seen: true }));
    renderAt("/");
    await arrivesAt("/overview");
    expect(await screen.findByRole("button", { name: "Free Beta" })).toBeTruthy();
    expect(screen.queryByRole("dialog", { name: TITLE })).toBeNull();
    expect(recordings()).toBe(0);
  });
});

describe("renaming the workspace", () => {

  afterEach(() => Reflect.deleteProperty(document, "visibilityState"));

  /** The server as `signedInAs` answers it, holding Acme's name, which a
   * `PATCH /tenants/t1` changes. Each session read can be held until the
   * test lets it answer, with the name as it stood when it was asked. */
  function serverHolding(routes: Routes) {
    let name = "Acme";
    const held: (() => void)[] = [];
    const state = { holdSessionReads: false, renames: [] as string[] };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input).replace(/^\/gateway/, "").split("?")[0];
        const method = init?.method ?? "GET";
        if (method === "PATCH" && path === "/tenants/t1") {
          name = JSON.parse(String(init?.body)).name;
          state.renames.push(name);
          return new Response(JSON.stringify({ id: "t1", name }), { status: 200 });
        }
        const [status, body] = routes[path] ?? [404, { detail: `unmocked ${path}` }];
        let answered = body;
        if (path === "/auth/session") {
          const current = body as Session;
          const named = (t: TenantMembership) => (t.id === "t1" ? { ...t, name } : t);
          answered = {
            ...current,
            tenant: current.tenant && named(current.tenant),
            tenants: current.tenants.map(named),
          };
          if (state.holdSessionReads) await new Promise<void>((resolve) => held.push(resolve));
        }
        if (path === "/tenants/current") answered = { ...(body as object), name };
        return new Response(JSON.stringify(answered), { status });
      }),
    );
    const release = () => held.splice(0).forEach((answer) => answer());
    return { state, release };
  }

  const retention: Routes = {
    "/tenants/t1/retention": [
      200,
      { message_retention_days: null, updated_at: null, updated_by_user_id: null },
    ],
  };

  const breadcrumb = () => screen.getByRole("button", { name: /Acme Group/ });

  it("shows a member the name with no way to change it, and says who can", async () => {
    serverHolding(signedInAs("member"));
    renderAt("/settings/general");
    expect(await screen.findByRole("heading", { name: "General" })).toBeTruthy();
    expect((screen.getByLabelText("Workspace name") as HTMLInputElement).value).toBe("Acme");
    expect(screen.getByText("An org admin or a workspace admin can change this.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Rename workspace" })).toBeNull();
  });

  it("puts the new name in the breadcrumb and the switcher as soon as it is updated", async () => {
    const { state } = serverHolding({
      ...signedInAs("workspace_admin", { tenants: [design, beta] }),
      ...retention,
    });
    renderAt("/settings/general");
    fireEvent.click(await screen.findByRole("button", { name: "Rename workspace" }));
    fireEvent.change(screen.getByLabelText("Workspace name"), {
      target: { value: "  Research  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Update" }));

    expect(await screen.findByText("Workspace renamed to Research.")).toBeTruthy();
    // Closing it keeps the name while it fades.
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(screen.queryByText("Workspace renamed to .")).toBeNull();
    await waitFor(() => expect(screen.queryByText("Workspace renamed to Research.")).toBeNull());
    expect(state.renames).toEqual(["Research"]);
    expect((screen.getByLabelText("Workspace name") as HTMLInputElement).value).toBe("Research");
    expect(breadcrumb().textContent).toContain("Research");

    fireEvent.click(breadcrumb());
    const switcher = await screen.findByRole("menu", { name: "Workspaces" });
    expect(within(switcher).getByText("Research")).toBeTruthy();
    expect(within(switcher).queryByText("Acme")).toBeNull();
  });

  it("reads the session again after a read already under way, which still has the old name", async () => {
    const { state, release } = serverHolding({
      ...signedInAs("org_admin", { tenants: [design] }),
      ...retention,
    });
    renderAt("/settings/general");
    fireEvent.click(await screen.findByRole("button", { name: "Rename workspace" }));

    // Coming back to the tab starts a read, held while the rename is made.
    state.holdSessionReads = true;
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    document.dispatchEvent(new Event("visibilitychange"));
    await waitFor(() =>
      expect(
        vi.mocked(fetch).mock.calls.filter(([input]) => String(input).endsWith("/auth/session")),
      ).toHaveLength(2),
    );

    fireEvent.change(screen.getByLabelText("Workspace name"), { target: { value: "Research" } });
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
    await waitFor(() => expect(state.renames).toEqual(["Research"]));
    state.holdSessionReads = false;
    release();

    expect(await screen.findByText("Workspace renamed to Research.")).toBeTruthy();
    expect(breadcrumb().textContent).toContain("Research");
  });
});

describe("a page that falls behind the server", () => {
  const originalLocation = window.location;
  const reload = vi.fn();

  beforeEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: { ...originalLocation, reload },
    });
  });

  afterEach(() => {
    reload.mockClear();
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: originalLocation,
    });
    Reflect.deleteProperty(document, "visibilityState");
  });

  async function restoreAfter(serverSession: Session) {
    mockFetch(signedInAs("org_admin", { tenants: [beta] }));
    renderAt("/settings/general");
    expect(await screen.findByRole("heading", { name: "General" })).toBeTruthy();
    mockFetch({ ...signedInAs("org_admin"), "/auth/session": [200, serverSession] });
    window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
    await waitFor(() => expect(fetch).toHaveBeenCalled());
  }

  it("reloads when the session has moved to another workspace", async () => {
    await restoreAfter(session({ state: "ready", tenant: beta, tenants: [acme, beta] }));
    await waitFor(() => expect(reload).toHaveBeenCalled());
  });

  it("stays as it is in the same workspace", async () => {
    await restoreAfter(session({ state: "ready", tenant: acme, tenants: [acme, beta] }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(reload).not.toHaveBeenCalled();
  });

  function comeBackToTheTab() {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    document.dispatchEvent(new Event("visibilitychange"));
  }

  it("reads the session once when a restore and a tab coming back arrive together", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/agents");
    await railLabels();
    mockFetch(signedInAs("member"));
    window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
    comeBackToTheTab();
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 0));
    const sessionReads = vi
      .mocked(fetch)
      .mock.calls.filter(([input]) => String(input).endsWith("/auth/session"));
    expect(sessionReads).toHaveLength(1);
  });

  it("warns, keeping the page, when the session cannot be read on coming back to the tab", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/settings/account");
    await railLabels();
    mockFetch({ ...signedInAs("member"), "/auth/session": [503, { detail: "server restarting" }] });
    comeBackToTheTab();
    expect(
      await screen.findByText(/Could not check your session with Switch: server restarting/),
    ).toBeTruthy();
    expect(await railLabels()).toContain("Agents");

    mockFetch(signedInAs("member"));
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(screen.queryByText(/Could not check your session with Switch/)).toBeNull(),
    );
  });

  it("fails loud when a restored page cannot be checked, since it may be another workspace's", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/agents");
    await railLabels();
    mockFetch({ ...signedInAs("member"), "/auth/session": [503, { detail: "server restarting" }] });
    window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
    expect(
      await screen.findByText(/Could not load your session: server restarting/),
    ).toBeTruthy();
  });

  it("follows a change of role when the tab comes back", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/settings/general");
    expect(await menuLabels("Settings")).not.toContain("Organization settings");

    mockFetch(signedInAs("org_admin"));
    comeBackToTheTab();

    await waitFor(async () =>
      expect(await menuLabels("Settings")).toContain("Organization settings"),
    );
    expect(reload).not.toHaveBeenCalled();
  });
});

describe("what the server's answers say about the session", () => {
  const originalLocation = window.location;
  const reload = vi.fn();

  beforeEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: { ...originalLocation, reload },
    });
  });

  afterEach(() => {
    reload.mockClear();
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: originalLocation,
    });
  });

  it("goes to sign-in once the session has ended, keeping the page to come back to", async () => {
    const routes = signedInAs("member");
    let sessionReads = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input).replace(/^\/gateway/, "").split("?")[0];
        if (path === "/auth/session" && sessionReads++ > 0)
          return new Response(JSON.stringify({ detail: "Session ended" }), { status: 401 });
        if (path === "/agents")
          return new Response(JSON.stringify({ detail: "Session ended" }), { status: 401 });
        const [status, body] = routes[path] ?? [404, { detail: `unmocked ${path}` }];
        return new Response(JSON.stringify(body), { status });
      }),
    );
    renderAt("/agents?q=ops");
    await waitFor(() => expect(reload).toHaveBeenCalled());
    expect(JSON.parse(window.sessionStorage.getItem("switch.workspaceLinkAfterSignIn") ?? "null")).toMatchObject({
      path: "/agents?q=ops",
      workspace: "t1",
    });
  });

  it("reads the session again when the server refuses something, and follows a change of role", async () => {
    mockFetch(signedInAs("org_admin"));
    renderAt("/settings/general");
    expect(await menuLabels("Settings")).toContain("Organization settings");

    mockFetch({
      ...signedInAs("member"),
      "/tenants/t1/invitations": [403, { detail: "Workspace admin access required" }],
    });
    await gatewayFetch("/gateway/tenants/t1/invitations", { method: "POST" });

    await waitFor(async () =>
      expect(await menuLabels("Settings")).not.toContain("Organization settings"),
    );
    expect(reload).not.toHaveBeenCalled();
  });

  it("names the workspace the page shows on its writes", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/agents");
    await railLabels();
    mockFetch({ ...signedInAs("member"), "/api-keys": [200, {}] });
    await gatewayFetch("/gateway/api-keys", { method: "POST" });
    const [, init] = vi.mocked(fetch).mock.calls[0];
    expect(new Headers(init?.headers).get("X-Switch-Workspace")).toBe("t1");
  });

  it("says the tab shows another workspace, offering a reload, when a write is refused for it", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/agents");
    await railLabels();
    mockFetch({
      ...signedInAs("member"),
      "/api-keys": [
        409,
        {
          detail: {
            error: "workspace_mismatch",
            message: "This tab is showing another workspace. Reload to continue.",
          },
        },
      ],
    });
    await gatewayFetch("/gateway/api-keys", { method: "POST" });

    const banner = await screen.findByText("This tab is showing another workspace. Reload to continue.");
    fireEvent.click(within(banner.closest("[role=alert]") as HTMLElement).getByRole("button", { name: "Reload" }));
    expect(reload).toHaveBeenCalled();
  });
});

describe("a link naming a workspace", () => {
  const originalLocation = window.location;
  const replace = vi.fn();

  beforeEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: { ...originalLocation, replace },
    });
  });

  afterEach(() => {
    replace.mockClear();
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: originalLocation,
    });
  });

  const origin = window.location.origin;
  const sessionReads = () =>
    vi.mocked(fetch).mock.calls.filter(([input]) => String(input).endsWith("/auth/session"))
      .length;

  const switchedTo = (tenantId: string) =>
    vi
      .mocked(fetch)
      .mock.calls.some(
        ([input, init]) =>
          String(input).endsWith(`/tenants/${tenantId}/switch`) && init?.method === "POST",
      );

  it("switches to it, then opens the same page there", async () => {
    mockFetch({
      ...signedInAs("member", { tenants: [beta] }),
      "/tenants/t2/switch": [200, { ok: true }],
    });
    renderAt("/rooms/r1?workspace=t2");
    await waitFor(() => expect(replace).toHaveBeenCalledWith(`${origin}/rooms/r1`));
    expect(switchedTo("t2")).toBe(true);
    expect(sessionReads()).toBe(1);
  });

  it("switches an organization admin to a workspace their role covers", async () => {
    const covered: TenantMembership = {
      id: "t3",
      slug: "acme-labs",
      name: "Acme Labs",
      role: "admin",
      organization_role: "org_admin",
      organization_id: "o1",
      archived_at: null,
    };
    mockFetch({
      ...signedInAs("org_admin", { tenants: [covered] }),
      "/tenants/t3/switch": [200, { ok: true }],
    });
    renderAt("/settings/org?workspace=t3");
    await waitFor(() => expect(replace).toHaveBeenCalledWith(`${origin}/settings/org`));
    expect(switchedTo("t3")).toBe(true);
  });

  it("picks it for a session that has not picked a workspace yet", async () => {
    mockFetch({
      "/auth/session": [200, session({ state: "needs_selection", tenants: [acme, beta] })],
      "/tenants/t2/switch": [200, { ok: true }],
    });
    renderAt("/settings?workspace=t2");
    await waitFor(() => expect(replace).toHaveBeenCalledWith(`${origin}/settings`));
  });

  it("stays, and drops it from the address, when the page is already there", async () => {
    mockFetch(signedInAs("member", { tenants: [beta] }));
    renderAt("/resources?tab=documents&workspace=t1#top");
    await railLabels();
    await landsOn("/resources?tab=documents#top");
    expect(switchedTo("t1")).toBe(false);
    expect(replace).not.toHaveBeenCalled();
    expect(sessionReads()).toBe(1);
    expect(screen.queryByText(/The link you followed/)).toBeNull();
  });

  it("does not switch to a workspace the session is not in, and says so", async () => {
    mockFetch(signedInAs("operator"));
    renderAt("/agents?workspace=t9");
    // The operator is also told where they act on someone else's.
    expect(
      await screen.findByText(
        `The link you followed is for a workspace you aren't in, so this is Acme. ${OPERATOR_ELSEWHERE}`,
      ),
    ).toBeTruthy();
    await landsOn("/agents");
    expect(switchedTo("t9")).toBe(false);
    expect(replace).not.toHaveBeenCalled();
  });

  it("says so on the workspace picker too", async () => {
    mockFetch({
      "/auth/session": [200, session({ state: "needs_selection", tenants: [acme, beta] })],
      "/feature-flags": [200, { flags: [] }],
    });
    renderAt("/?workspace=t9");
    expect(await screen.findByText("Choose a workspace")).toBeTruthy();
    expect(
      screen.getByText("The link you followed is for a workspace you aren't in."),
    ).toBeTruthy();
  });

  it("says so to someone in no workspace yet, and to someone holding an invitation", async () => {
    mockFetch({
      "/auth/session": [200, session({ state: "needs_workspace" })],
      "/feature-flags": [200, { flags: [] }],
    });
    renderAt("/?workspace=t9");
    expect(await screen.findByText("Welcome to Switch")).toBeTruthy();
    expect(
      screen.getByText("The link you followed is for a workspace you aren't in."),
    ).toBeTruthy();
    cleanup();

    storePendingInvite("invite-token");
    renderAt("/?workspace=t9");
    expect(await screen.findByText("Join a workspace")).toBeTruthy();
    expect(
      screen.getByText("The link you followed is for a workspace you aren't in."),
    ).toBeTruthy();
  });

  it("lets the notice be put away", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/agents?workspace=t9");
    const notice = await screen.findByText(/The link you followed/);
    fireEvent.click(within(notice.closest('[role="alert"]') as HTMLElement).getByRole("button"));
    await waitFor(() => expect(screen.queryByText(/The link you followed/)).toBeNull());
  });

  it("says why when the switch is refused, and opens the page where it was", async () => {
    mockFetch({
      ...signedInAs("member", { tenants: [beta] }),
      "/tenants/t2/switch": [403, { detail: "Not a member of this workspace" }],
    });
    renderAt("/agents?workspace=t2");
    expect(
      await screen.findByText(
        /Couldn't switch to the workspace the link you followed is for: Not a member of this workspace/,
      ),
    ).toBeTruthy();
    await landsOn("/agents");
    expect(replace).not.toHaveBeenCalled();
  });

  it("keeps the link for a signed-out visitor, and follows it once they sign in", async () => {
    mockFetch({
      "/auth/session": [401, { detail: "Not authenticated" }],
      "/auth/config": [200, authConfig],
      "/auth/login": [200, { id: "u1", name: "Ada", email: "ada@example.com" }],
    });
    renderAt("/rooms/r1?tab=documents&workspace=t2");
    expect(await screen.findByRole("heading", { name: "Sign in to Switch Rooms" })).toBeTruthy();
    expect(switchedTo("t2")).toBe(false);

    fireEvent.change(await screen.findByLabelText(/^Email/), {
      target: { value: "ada@example.com" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Continue with email" }));
    fireEvent.change(await screen.findByLabelText(/^Password/), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith(`${origin}/rooms/r1?tab=documents&workspace=t2`),
    );
  });

  it("follows a kept link on the first load signed in, as after a sign-in provider", async () => {
    keepLinkForSignIn({ path: "/agents/a1", workspace: "t2" });
    mockFetch(signedInAs("member", { tenants: [beta] }));
    renderAt("/");
    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith(`${origin}/agents/a1?workspace=t2`),
    );
    expect(window.sessionStorage.length).toBe(0);
  });

  it("does not hand a kept link to the next person after signing out", async () => {
    mockFetch({
      ...signedInAs("member"),
      "/auth/logout": [200, {}],
    });
    renderAt("/agents");
    await railLabels();
    keepLinkForSignIn({ path: "/agents/a1", workspace: "t2" });
    fireEvent.click(await screen.findByRole("button", { name: "Account menu" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Sign out" }));
    await waitFor(() => expect(window.sessionStorage.length).toBe(0));
  });
});

const signedOut: Routes = { "/auth/session": [401, { detail: "Not authenticated" }] };

describe("signing in", () => {
  it("goes straight to the identity provider when it is the only way in, to come back to the page asked for", async () => {
    mockFetch({
      ...signedOut,
      "/auth/config": [200, { ...authConfig, password_login_enabled: false, signup_mode: "invite_only" }],
    });
    renderAt("/rooms");
    await waitFor(() =>
      expect(leaveFor).toHaveBeenCalledWith("/gateway/auth/oidc/login?next=%2Frooms"),
    );
    expect(leaveFor).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("heading", { name: "Sign in to Switch Rooms" })).toBeNull();
    expect(screen.getByLabelText("Signing you in")).toBeTruthy();
  });

  it("goes straight to the single configured login option", async () => {
    mockFetch({
      ...signedOut,
      "/auth/config": [
        200,
        {
          ...authConfig,
          password_login_enabled: false,
          oidc_login_options: [{ id: "google", label: "Google" }],
        },
      ],
    });
    renderAt("/");
    await waitFor(() =>
      expect(leaveFor).toHaveBeenCalledWith("/gateway/auth/oidc/login?provider=google"),
    );
  });

  it("offers a choice instead of going anywhere when there is one to make", async () => {
    mockFetch({
      ...signedOut,
      "/auth/config": [
        200,
        {
          ...authConfig,
          password_login_enabled: false,
          oidc_login_options: [
            { id: "google", label: "Google" },
            { id: "microsoft", label: "Microsoft" },
          ],
        },
      ],
    });
    renderAt("/");
    expect(await screen.findByRole("button", { name: "Continue with Google" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
    expect(screen.queryByText("or")).toBeNull();
    expect(leaveFor).not.toHaveBeenCalled();
  });

  it("does not hand someone who signed out back to the identity provider", async () => {
    markSignedOut();
    mockFetch({
      ...signedOut,
      "/auth/config": [200, { ...authConfig, password_login_enabled: false }],
    });
    renderAt("/");
    expect(await screen.findByText("You're signed out.")).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Continue with Example SSO" })).toBeTruthy();
    expect(leaveFor).not.toHaveBeenCalled();
  });

  it("remembers a sign-out, so the sign-in page that follows waits to be asked", async () => {
    mockFetch({
      ...signedInAs("member"),
      "/auth/logout": [200, { ok: true }],
      "/auth/config": [200, { ...authConfig, password_login_enabled: false }],
    });
    renderAt("/rooms");
    fireEvent.click(await screen.findByRole("button", { name: "Account menu" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Sign out" }));
    expect(await screen.findByText("You're signed out.")).toBeTruthy();
    expect(signedOutOnPurpose()).toBe(true);
    expect(leaveFor).not.toHaveBeenCalled();
  });

  it("forgets the sign-out once someone is signed in again", async () => {
    markSignedOut();
    mockFetch(signedInAs("member"));
    renderAt("/rooms");
    await railLabels();
    expect(signedOutOnPurpose()).toBe(false);
  });

  it("stops handing off, and says so, when the last sign-in did not finish", async () => {
    noteHandOff(Date.now());
    mockFetch({
      ...signedOut,
      "/auth/config": [200, { ...authConfig, password_login_enabled: false }],
    });
    renderAt("/");
    expect(await screen.findByText(/Signing in didn't finish, so you're back here/)).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Continue with Example SSO" })).toBeTruthy();
    expect(leaveFor).not.toHaveBeenCalled();
  });

  it("says why the last sign-in failed, and waits to be asked rather than handing off again", async () => {
    mockFetch({
      ...signedOut,
      "/auth/config": [200, { ...authConfig, password_login_enabled: false }],
    });
    renderAt("/login?sign_in_error=impersonation&next=%2Frooms");
    expect(
      await screen.findByText(
        "Switch can't be signed in to on someone else's behalf. Sign in as yourself.",
      ),
    ).toBeTruthy();
    // Said once: dropped from the address, so a reload hands off as usual.
    await landsOn("/login?next=%2Frooms");
    expect(await screen.findByRole("button", { name: "Continue with Example SSO" })).toBeTruthy();
    expect(leaveFor).not.toHaveBeenCalled();
  });

  it("tells an unconfirmed password account how to link its single sign-on", async () => {
    mockFetch(signedOut);
    renderAt("/login?sign_in_error=email_unconfirmed_link");
    expect(
      await screen.findByText(
        "Sign in with your password and confirm your email address first, or ask your administrator to confirm it.",
      ),
    ).toBeTruthy();
    expect(leaveFor).not.toHaveBeenCalled();
  });

  it("says why a sign-in failed even while an earlier session still stands", async () => {
    // Signing in again for an organization change, say, from a browser whose
    // session goes on: the reason isn't dropped on the way to the page.
    mockFetch(signedInAs("member"));
    renderAt("/login?sign_in_error=account_conflict&next=%2Fsettings%2Forg%2Fgeneral");
    expect(
      await screen.findByText(/isn't linked to this sign-in yet[\s\S]*still signed in as before/),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await landsOn("/settings/org/general");
  });

  it("says why a sign-in failed to someone still setting up, then goes on", async () => {
    // Signing in again from onboarding (to pick up an invitation, say).
    mockFetch({
      "/auth/session": [200, session({ state: "needs_workspace" })],
      "/feature-flags": [200, { flags: [] }],
    });
    renderAt("/login?sign_in_error=cancelled");
    expect(await screen.findByText(/Signing in was cancelled\.[\s\S]*still signed in as before/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await landsOn("/");
    expect(await screen.findByText("Welcome to Switch")).toBeTruthy();
  });

  it("names a sign-in failure it has no words for", async () => {
    mockFetch({ ...signedOut, "/auth/config": [200, authConfig] });
    renderAt("/login?sign_in_error=something_new");
    expect(await screen.findByText("Signing in didn't finish (something_new). Try again.")).toBeTruthy();
  });

  it("says what signing out could not end, once, on the sign-in page it comes back to", async () => {
    keepSignOutNotice("2 sign-ins at WorkOS could not be ended.");
    mockFetch({
      ...signedOut,
      "/auth/config": [200, { ...authConfig, password_login_enabled: false }],
    });
    renderAt("/login");
    expect(await screen.findByText("2 sign-ins at WorkOS could not be ended.")).toBeTruthy();
    expect(leaveFor).not.toHaveBeenCalled();
    expect(readSignOutNotice()).toBeNull();
  });

  it("comes back to the page asked for after signing in with a password", async () => {
    mockFetch({ ...signedOut, "/auth/config": [200, authConfig] });
    renderAt("/rooms");
    await landsOn("/login?next=%2Frooms");
    mockFetch({ ...signedInAs("member"), "/auth/login": [200, { id: "u1" }] });
    fireEvent.change(await screen.findByLabelText(/Email/), { target: { value: "ada@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue with email" }));
    fireEvent.change(await screen.findByLabelText(/Password/), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await landsOn("/rooms");
  });

  it("lands on the home page when told to come back somewhere off the dashboard", async () => {
    mockFetch(signedInAs("member"));
    renderAt("/login?next=%2F%2Felsewhere.example.test%2F");
    await landsOn("/");
  });

  it("asks to choose an organization where each has one workspace", async () => {
    mockFetch({
      "/auth/session": [
        200,
        session({
          state: "needs_selection",
          tenants: [beta, acme],
          organizations_in_directory: true,
        }),
      ],
      "/feature-flags": [200, { flags: [] }],
      "/organizations": [
        200,
        [
          { id: "o1", slug: "acme-group", name: "Acme Group", role: "org_admin" },
          { id: "o2", slug: "beta-holdings", name: "Beta Holdings", role: "member" },
        ],
      ],
    });
    renderAt("/");
    expect(await screen.findByRole("heading", { name: "Choose an organization" })).toBeTruthy();
    // The rows are the organizations, not their workspaces, under no heading.
    expect(await screen.findByRole("button", { name: /Acme Group/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Beta Holdings/ })).toBeTruthy();
    expect(screen.queryByText("Acme", { exact: true })).toBeNull();
  });

  it("signs out, and says what could not be ended, when some sign-ins elsewhere stay", async () => {
    mockFetch({
      ...signedInAs("member"),
      "/auth/sessions/revoke": [
        502,
        { detail: "1 sign-in at WorkOS could not be ended.", end_session_url: null },
      ],
      "/auth/config": [200, authConfig],
    });
    renderAt("/rooms");
    fireEvent.click(await screen.findByRole("button", { name: "Account menu" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Sign out of all devices" }));
    expect(await screen.findByRole("heading", { name: "Sign in to Switch Rooms" })).toBeTruthy();
    expect(await screen.findByText("1 sign-in at WorkOS could not be ended.")).toBeTruthy();
    expect(signedOutOnPurpose()).toBe(true);
  });
});

describe("signing out of a sign-in at WorkOS", () => {
  const originalLocation = window.location;
  const assign = vi.fn();

  beforeEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: { ...originalLocation, assign },
    });
  });

  afterEach(() => {
    assign.mockClear();
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: originalLocation,
    });
  });

  it("leaves for WorkOS to end it, coming back to a sign-in that hands straight off again", async () => {
    // An invitation to follow, so the screen is the one before a workspace,
    // which the next person to sign in must not inherit.
    storePendingInvite("abc");
    mockFetch({
      ...signedInAs("org_admin"),
      "/auth/logout": [200, { ok: true, end_session_url: "https://auth.example.test/logout" }],
    });
    renderAt("/");
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://auth.example.test/logout"));
    expect(signedOutOnPurpose()).toBe(false);
    expect(window.sessionStorage.getItem("switch.pendingInvite")).toBeNull();
  });

  it("keeps what signing out of every device could not end for the page it comes back to", async () => {
    mockFetch({
      ...signedInAs("member"),
      "/auth/sessions/revoke": [
        502,
        {
          detail: "1 sign-in at WorkOS could not be ended.",
          end_session_url: "https://auth.example.test/logout",
        },
      ],
    });
    renderAt("/rooms");
    fireEvent.click(await screen.findByRole("button", { name: "Account menu" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Sign out of all devices" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://auth.example.test/logout"));
    expect(readSignOutNotice()).toBe("1 sign-in at WorkOS could not be ended.");
  });
});
