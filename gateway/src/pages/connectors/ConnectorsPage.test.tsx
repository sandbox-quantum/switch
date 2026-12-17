import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ServiceConnection } from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { pastedConnector, serviceConnection } from "../../test/serviceConnection";
import ConnectorsPage from "./ConnectorsPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

function signedIn({
  admin = false,
  setsUpApps = false,
  orgAdmin = false,
  inOrganization = false,
  customConnectors = false,
} = {}) {
  vi.mocked(useAuth).mockReturnValue({
    session: {
      user: { id: "me", name: "Ada", email: "ada@example.test", is_operator: false },
      tenant: { id: "t1", slug: "acme", name: "Acme", role: admin ? "admin" : "member", organization_role: null, organization_id: "o1" },
    },
    capabilities: {
      administersWorkspace: admin,
      administersOrganization: orgAdmin,
      inOrganization,
      canManageConnectorApps: setsUpApps,
      features: { custom_connectors: customConnectors },
    },
    isOperator: false,
  } as unknown as ReturnType<typeof useAuth>);
}

interface Call {
  method: string;
  path: string;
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
      calls.push({ method, path });
      const key = `${method} ${path}`;
      if (!(key in routes)) return new Response(JSON.stringify({ detail: `unmocked ${key}` }), { status: 404 });
      const reply = routes[key];
      if (reply instanceof Reply) return new Response(JSON.stringify(reply.body), { status: reply.status });
      return new Response(JSON.stringify(reply), { status: 200 });
    }),
  );
  return calls;
}

const google = serviceConnection({
  slug: "google-workspace",
  name: "Google Workspace",
  category: "Productivity",
  description: "Drive, Docs and Calendar.",
  web_sign_in: true,
});
const atlassian = serviceConnection({ slug: "atlassian", name: "Atlassian", category: "Project management" });
const datadog = serviceConnection({
  slug: "datadog",
  name: "Datadog",
  category: "Observability",
  auth_type: "api_key",
  key: { fields: [{ name: "api_key", label: "API key", secret: true, help: null, choices: null }], help_url: null },
});
const asana = serviceConnection({ slug: "asana", name: "Asana", enabled: false, connectable: false });

function Where() {
  const location = useLocation();
  return <output data-testid="where">{location.pathname + location.search}</output>;
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/connectors"]}>
      <Routes>
        <Route path="/connectors" element={<ConnectorsPage />} />
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}


const originalLocation = window.location;
const assign = vi.fn();

describe("the Connectors catalogue", () => {
  beforeEach(() => {
    Object.defineProperty(window, "location", { configurable: true, writable: true, value: { ...originalLocation, assign } });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    assign.mockClear();
    Object.defineProperty(window, "location", { configurable: true, writable: true, value: originalLocation });
  });

  it("offers Add custom connector only with the custom_connectors flag on", async () => {
    answer({ "GET /service-connections": { connections: [google] } });
    signedIn();
    renderPage();
    expect(await screen.findByText("Google Workspace")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Add custom connector" })).toBeNull();
    cleanup();

    signedIn({ customConnectors: true });
    renderPage();
    expect(await screen.findByRole("button", { name: "Add custom connector" })).toBeTruthy();
  });

  it("opens on Discover with everything, what isn't built yet last, and Yours has what is connected", async () => {
    signedIn();
    const connected: ServiceConnection = { ...atlassian, status: "active", can_revoke: true };
    answer({ "GET /service-connections": { connections: [asana, connected, datadog, google] } });
    renderPage();

    expect(await screen.findByRole("img", { name: "Atlassian connected" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Discover" }).getAttribute("aria-pressed")).toBe("true");
    const soon = screen.getByRole("region", { name: /^Coming soon/ });
    expect(within(soon).getByText("Asana")).toBeTruthy();
    expect(within(soon).queryByText("Datadog")).toBeNull();
    const shown = screen.getAllByText(/^(Google Workspace|Atlassian|Datadog|Asana)$/).map((node) => node.textContent);
    expect(shown).toEqual(["Atlassian", "Datadog", "Google Workspace", "Asana"]);

    fireEvent.click(screen.getByRole("button", { name: "Yours" }));
    expect(screen.getByText("Atlassian")).toBeTruthy();
    expect(screen.queryByText("Google Workspace")).toBeNull();
    expect(screen.getByRole("img", { name: "Atlassian connected" })).toBeTruthy();
  });

  it("searches the coming soon section too, and leaves out a section with no match", async () => {
    signedIn();
    answer({ "GET /service-connections": { connections: [asana, datadog, google] } });
    renderPage();

    expect(await screen.findByText("Google Workspace")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Search connectors"), { target: { value: "asana" } });
    expect(screen.queryByRole("heading", { name: /^Supported/ })).toBeNull();
    expect(within(screen.getByRole("region", { name: /^Coming soon/ })).getByText("Asana")).toBeTruthy();
    expect(screen.queryByText("Datadog")).toBeNull();
  });

  it("says on an empty Yours that nothing is connected yet, with a way back to Discover", async () => {
    signedIn();
    answer({ "GET /service-connections": { connections: [google] } });
    renderPage();

    expect(await screen.findByText("Google Workspace")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Discover" }).getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "Yours" }));
    expect(screen.getByText(/You have not connected anything yet\./)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Browse all connectors" }));
    expect(screen.getByRole("button", { name: "Discover" }).getAttribute("aria-pressed")).toBe("true");
  });

  it("ends Yours with a way to the rest of the catalogue on Discover", async () => {
    signedIn();
    const connected: ServiceConnection = { ...atlassian, status: "active", can_revoke: true };
    answer({ "GET /service-connections": { connections: [asana, connected, datadog, google] } });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Yours" }));
    fireEvent.click(await screen.findByRole("button", { name: "Browse all connectors" }));
    expect(screen.getByRole("button", { name: "Discover" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText("Google Workspace")).toBeTruthy();
  });

  it("points a search on Yours that matches nothing connected at Discover, keeping the search", async () => {
    signedIn();
    const connected: ServiceConnection = { ...atlassian, status: "active", can_revoke: true };
    answer({ "GET /service-connections": { connections: [asana, connected, datadog, google] } });
    renderPage();
    expect(await screen.findByText("Atlassian")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Yours" }));
    const search = screen.getByLabelText("Search connectors");

    fireEvent.change(search, { target: { value: "drive" } });
    expect(screen.getByText(/None of your connectors match “drive”\./)).toBeTruthy();
    fireEvent.change(search, { target: { value: "asana" } });
    expect(screen.getByText(/None of your connectors match “asana”\./)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Search Discover for “asana”" }));
    expect(screen.getByRole("button", { name: "Discover" }).getAttribute("aria-pressed")).toBe("true");
    expect((search as HTMLInputElement).value).toBe("asana");
    expect(within(screen.getByRole("region", { name: /^Coming soon/ })).getByText("Asana")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Yours" }));
    fireEvent.change(search, { target: { value: "zzz" } });
    expect(screen.getByText('No connector matches “zzz”.')).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Search Discover/ })).toBeNull();
  });

  it("connects through the sign-in that comes back here, from the card's plus", async () => {
    signedIn();
    const calls = answer({
      "GET /service-connections": { connections: [google] },
      "POST /service-connections/google-workspace/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Connect Google Workspace" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-1"));
    expect(calls).toContainEqual({ method: "POST", path: "/service-connections/google-workspace/flows/web" });
  });

  it("asks the level from the card's plus where there is one to pick, then signs in at it", async () => {
    signedIn();
    const drive = serviceConnection({ slug: "drive", name: "Drive", web_sign_in: true, connect_levels: ["read", "write"] });
    const calls = answer({
      "GET /service-connections": { connections: [drive] },
      "POST /service-connections/drive/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Connect Drive" }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Drive" });
    expect(calls.filter((call) => call.method === "POST")).toEqual([]);
    fireEvent.click(within(within(dialog).getByTestId("connect-level-choice")).getByRole("button", { name: "Read only" }));
    fireEvent.click(within(dialog).getByRole("button", { name: /^Continue to / }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-1"));
    expect(calls).toContainEqual({ method: "POST", path: "/service-connections/drive/flows/web" });
  });

  it("lists a replaced connector only while it is still connected", async () => {
    signedIn();
    const replaced = { ...google, replaced_by: ["drive"] };
    const drive = serviceConnection({ slug: "drive", name: "Drive", web_sign_in: true });
    answer({ "GET /service-connections": { connections: [replaced, drive] } });
    renderPage();

    expect(await screen.findByText("Drive")).toBeTruthy();
    expect(screen.queryByText("Google Workspace")).toBeNull();
    cleanup();

    answer({
      "GET /service-connections": {
        connections: [{ ...replaced, status: "active", can_revoke: true }, drive],
      },
    });
    renderPage();
    expect(await screen.findByText("Google Workspace")).toBeTruthy();
    expect(screen.getByText("Legacy")).toBeTruthy();
    expect(screen.getByText("Now separate connectors. Yours keeps working.")).toBeTruthy();
  });

  it("marks a connector that reaches less than the whole service, before and after connecting", async () => {
    signedIn();
    const limit = "Reaches only files created through this connection.";
    const drive = serviceConnection({ slug: "drive", name: "Drive", web_sign_in: true, access_limit: limit });
    answer({ "GET /service-connections": { connections: [drive] } });
    renderPage();
    expect(await screen.findByText("Limited")).toBeTruthy();
    expect(screen.getByText(limit)).toBeTruthy();
    cleanup();

    answer({ "GET /service-connections": { connections: [{ ...drive, status: "active", can_revoke: true }] } });
    renderPage();
    expect(await screen.findByText("Limited")).toBeTruthy();
    expect(screen.getByText(limit)).toBeTruthy();
  });

  it("says Google will warn of an unverified app before leaving for it, from the card's plus", async () => {
    signedIn();
    answer({
      "GET /service-connections": { connections: [{ ...google, publisher: "Google", app_in_review: true }] },
      "POST /service-connections/google-workspace/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize?state=flow-1" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Connect Google Workspace" }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Google Workspace" });
    expect(within(dialog).getByText("Google will warn that this app isn't verified")).toBeTruthy();
    expect(assign).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Continue to Google" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-1"));
  });

  it("asks how to sign in, from the card's plus, where the vendor's admin must approve Switch first", async () => {
    signedIn();
    const calls = answer({
      "GET /service-connections": {
        connections: [serviceConnection({ slug: "atlassian", name: "Atlassian", publisher: "Atlassian", web_sign_in: true, manual_sign_in: true })],
      },
      "POST /service-connections/atlassian/flows/web": { id: "flow-4", url: "https://switch.example.test/authorize?state=flow-4" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Connect Atlassian" }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Atlassian" });
    expect(assign).not.toHaveBeenCalled();
    expect(calls.some((call) => call.method === "POST")).toBe(false);
    expect((within(dialog).getByRole("radio", { name: /Sign in with a manual step/ }) as HTMLInputElement).checked).toBe(true);
    fireEvent.click(within(dialog).getByRole("radio", { name: /Sign in directly/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Sign in at Atlassian" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-4"));
  });

  it("asks for the region a sign-in needs before leaving for it", async () => {
    signedIn();
    answer({
      "GET /service-connections": {
        connections: [
          serviceConnection({
            slug: "amplitude",
            name: "Amplitude",
            publisher: "Amplitude",
            web_sign_in: true,
            sign_in_choices: [
              { name: "region", label: "Amplitude region", secret: false, help: null, choices: ["US", "EU"] },
            ],
          }),
        ],
      },
      "POST /service-connections/amplitude/flows/web": { id: "flow-3", url: "https://switch.example.test/authorize?state=flow-3" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Connect Amplitude" }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Amplitude" });
    expect(assign).not.toHaveBeenCalled();
    fireEvent.mouseDown(within(dialog).getByRole("combobox", { name: "Amplitude region" }));
    fireEvent.click(await screen.findByRole("option", { name: "EU" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Sign in at Amplitude" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/authorize?state=flow-3"));
    const posted = vi
      .mocked(fetch)
      .mock.calls.find(([input, init]) => String(input).endsWith("/amplitude/flows/web") && init?.method === "POST");
    expect(JSON.parse(String(posted?.[1]?.body))).toEqual({ choices: { region: "EU" } });
  });

  it("connects GitHub from its card through its own App's flow", async () => {
    signedIn();
    const calls = answer({
      "GET /service-connections": { connections: [serviceConnection({ slug: "github", name: "GitHub", web_sign_in: true })] },
      "POST /provider-connections/github/flows/web": { id: "flow-2", url: "https://switch.example.test/gh?state=flow-2" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Connect GitHub" }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://switch.example.test/gh?state=flow-2"));
    expect(calls).toContainEqual({ method: "POST", path: "/provider-connections/github/flows/web" });
  });

  it("gives the plus back when the browser returns the page from its cache", async () => {
    signedIn();
    answer({
      "GET /service-connections": { connections: [google] },
      "POST /service-connections/google-workspace/flows/web": { id: "flow-1", url: "https://switch.example.test/authorize" },
    });
    renderPage();

    const plus = await screen.findByRole("button", { name: "Connect Google Workspace" });
    fireEvent.click(plus);
    await waitFor(() => expect(assign).toHaveBeenCalled());
    expect((plus as HTMLButtonElement).disabled).toBe(true);
    act(() => {
      window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
    });
    expect((screen.getByRole("button", { name: "Connect Google Workspace" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("stays on Discover after connecting the first one", async () => {
    signedIn();
    const connections = [datadog, google];
    answer({
      "GET /service-connections": { connections },
      "PUT /service-connections/datadog/key": { warning: null, external_identity: "org-1" },
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Connect Datadog" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText("API key"), { target: { value: "dd-key" } });
    connections[0] = { ...datadog, status: "active", can_revoke: true };
    fireEvent.click(within(dialog).getByRole("button", { name: "Connect" }));

    expect(await screen.findByRole("img", { name: "Datadog connected" })).toBeTruthy();
    expect(screen.getByText("Connected Datadog.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Discover" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText("Google Workspace")).toBeTruthy();
  });

  it("says why a sign-in could not start", async () => {
    signedIn();
    answer({
      "GET /service-connections": { connections: [google] },
      "POST /service-connections/google-workspace/flows/web": new Reply(409, { detail: "Google Workspace can't be connected from the web here." }),
    });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Connect Google Workspace" }));
    expect(await screen.findByText("Google Workspace can't be connected from the web here.")).toBeTruthy();
    expect(assign).not.toHaveBeenCalled();
  });

  it("takes a key from the card's plus, and offers none where the sign-in finishes in Console", async () => {
    signedIn();
    answer({ "GET /service-connections": { connections: [atlassian, datadog] } });
    renderPage();

    expect(await screen.findByText("Atlassian")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Connect Atlassian" })).toBeNull();
    // The card says where it connects, rather than leaving the plus missing.
    expect(screen.getAllByText("Connect in Switch Console.")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Connect Datadog" }));
    expect(within(await screen.findByRole("dialog")).getByLabelText("API key")).toBeTruthy();
  });

  it("takes a token pasted in place of a sign-in from the card's plus", async () => {
    signedIn();
    answer({ "GET /service-connections": { connections: [pastedConnector()] } });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Connect Datadog" }));
    const dialog = await screen.findByRole("dialog", { name: "Connect Datadog with a personal access token" });
    expect(within(dialog).getByRole("combobox", { name: "Datadog site" })).toBeTruthy();
    expect(within(dialog).getByLabelText("Personal access token")).toBeTruthy();
  });

  it("shows a connector the workspace has off, saying so, with no way to connect it", async () => {
    signedIn();
    answer({
      "GET /service-connections": {
        connections: [{ ...google, workspace_enabled: false, decided_by: "workspace" }],
      },
    });
    renderPage();

    expect(await screen.findByText("Off in this workspace")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Connect Google Workspace" })).toBeNull();
  });

  it("lists the ones that can't be used here last in their section", async () => {
    signedIn();
    const off = { ...google, workspace_enabled: false, decided_by: "workspace" as const };
    const unavailable = { ...atlassian, connectable: false, unavailable_reason: "Not set up." };
    answer({ "GET /service-connections": { connections: [off, unavailable, datadog, asana] } });
    renderPage();

    expect(await screen.findByText("Off in this workspace")).toBeTruthy();
    const shown = screen.getAllByText(/^(Google Workspace|Atlassian|Datadog|Asana)$/).map((node) => node.textContent);
    expect(shown).toEqual(["Datadog", "Google Workspace", "Atlassian", "Asana"]);
  });

  it("lists a connection the workspace has off last on Yours too", async () => {
    signedIn();
    const mine = { status: "active" as const, can_revoke: true };
    const off = { ...google, ...mine, workspace_enabled: false, decided_by: "workspace" as const };
    answer({ "GET /service-connections": { connections: [off, { ...datadog, ...mine }] } });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Yours" }));
    const shown = screen.getAllByText(/^(Google Workspace|Datadog)$/).map((node) => node.textContent);
    expect(shown).toEqual(["Datadog", "Google Workspace"]);
  });

  it("says when Switch offers no connectors at all", async () => {
    signedIn();
    answer({ "GET /service-connections": { connections: [] } });
    renderPage();

    expect(await screen.findByText("Switch offers no connectors yet.")).toBeTruthy();
  });

  it("says in a few words why a connector nobody can connect here can't be used", async () => {
    signedIn();
    answer({
      "GET /service-connections": {
        connections: [
          {
            ...google,
            connectable: false,
            unavailable_code: "needs_public_url",
            unavailable_reason: "Google Workspace needs Switch's public address.",
          },
        ],
      },
    });
    renderPage();

    expect(await screen.findByText("Can't be set up here")).toBeTruthy();
    expect(screen.getByText("Google Workspace needs Switch's public address.")).toBeTruthy();
    expect(screen.queryByText("Unavailable")).toBeNull();
    expect(screen.queryByRole("button", { name: "Connect Google Workspace" })).toBeNull();
  });

  it("offers whoever sets up connector apps to set up one whose app isn't, and tells anyone else why not", async () => {
    signedIn({ setsUpApps: true });
    const notSetUp = {
      ...google,
      connectable: false,
      unavailable_code: "app_not_set_up",
      unavailable_reason: "Switch's Google Workspace app isn't set up.",
    };
    answer({ "GET /service-connections": { connections: [notSetUp] } });
    renderPage();

    expect(await screen.findByText("Needs setup")).toBeTruthy();
    expect(screen.queryByText("Unavailable")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Set up Google Workspace" }));
    expect(screen.getByTestId("where").textContent).toBe("/settings/org/connector-apps?set_up=google-workspace");

    cleanup();
    signedIn();
    answer({ "GET /service-connections": { connections: [notSetUp] } });
    renderPage();
    expect(await screen.findByText("Needs setup")).toBeTruthy();
    expect(screen.getByText("Waiting on whoever runs Switch to set up Google Workspace's app.")).toBeTruthy();
    expect(screen.queryByText("Unavailable")).toBeNull();
    expect(screen.queryByRole("button", { name: "Set up Google Workspace" })).toBeNull();
  });

  it("sends whoever sets up a product's shared app to that app, naming it", async () => {
    signedIn({ setsUpApps: true });
    const docs = serviceConnection({
      slug: "docs",
      name: "Docs",
      connectable: false,
      unavailable_code: "app_not_set_up",
      unavailable_reason: "Google's connector app isn't set up on this server yet.",
      app: { slug: "google-workspace", name: "Google" },
    });
    answer({ "GET /service-connections": { connections: [docs] } });
    renderPage();

    expect(await screen.findByText("Needs setup")).toBeTruthy();
    expect(screen.getByText("Needs setup").getAttribute("title")).toBe(
      "Set up the Google app once, and everyone here can connect Docs.",
    );
    fireEvent.click(screen.getByRole("button", { name: /^Set up / }));
    expect(screen.getByTestId("where").textContent).toBe("/settings/org/connector-apps?set_up=google-workspace");

    cleanup();
    signedIn();
    answer({ "GET /service-connections": { connections: [docs] } });
    renderPage();
    expect(await screen.findByText("Waiting on whoever runs Switch to set up the Google app.")).toBeTruthy();
  });

  it("sends an organization admin to set up their organization's app, in a workspace that belongs to an organization", async () => {
    const notSetUp = {
      ...google,
      connectable: false,
      unavailable_code: "app_not_set_up",
      unavailable_reason: "Switch's Google Workspace app isn't set up.",
    };
    signedIn({ orgAdmin: true, inOrganization: true });
    answer({ "GET /service-connections": { connections: [notSetUp] } });
    renderPage();

    expect(await screen.findByText("Needs setup")).toBeTruthy();
    expect(screen.getByText("Needs setup").getAttribute("title")).toBe(
      "Set up Google Workspace's app for your organization once, and everyone in it can connect Google Workspace.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Set up Google Workspace" }));
    expect(screen.getByTestId("where").textContent).toBe(
      "/settings/org/connectors?tab=apps&app=google-workspace&setup=google-workspace",
    );

    cleanup();
    signedIn({ inOrganization: true });
    answer({ "GET /service-connections": { connections: [notSetUp] } });
    renderPage();
    expect(await screen.findByText("Needs setup")).toBeTruthy();
    expect(
      screen.getByText(
        "Waiting on an organization admin to set up Google Workspace's app. Ask one to set it up under Organization settings › Connectors.",
      ),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Set up Google Workspace" })).toBeNull();
  });

  it("marks a connection that needs a fresh sign-in", async () => {
    signedIn();
    answer({
      "GET /service-connections": { connections: [{ ...google, status: "needs_reauthorization", can_revoke: true }] },
    });
    renderPage();

    expect(await screen.findByText("Reconnect needed")).toBeTruthy();
    expect(screen.getByText("It needs a fresh sign-in before agents can use it again.")).toBeTruthy();
    expect(screen.queryByRole("img", { name: "Google Workspace connected" })).toBeNull();
  });

  it("lets a workspace admin turn on, from its card, a connector the workspace has off", async () => {
    signedIn({ admin: true });
    const off = { ...google, workspace_enabled: false, decided_by: "workspace" as const };
    const calls = answer({
      "GET /service-connections": { connections: [off] },
      "GET /workspace/services": { services: [] },
      "PUT /workspace/services/google-workspace": { warning: null },
    });
    renderPage();

    expect(await screen.findByText("Turn it on so people in this workspace can connect it.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Turn on Google Workspace" }));
    expect(await screen.findByText("Google Workspace is on in Acme.")).toBeTruthy();
    expect(calls).toContainEqual({ method: "PUT", path: "/workspace/services/google-workspace" });
    expect(screen.getByRole("button", { name: /Manage in Settings/ })).toBeTruthy();
  });

  it("tells a member who can turn on a connector the workspace has off", async () => {
    signedIn();
    answer({
      "GET /service-connections": { connections: [{ ...google, workspace_enabled: false, decided_by: "workspace" }] },
    });
    renderPage();

    expect(await screen.findByText("Ask a workspace admin to turn it on.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Turn on Google Workspace" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Manage in Settings/ })).toBeNull();
  });

  it("shows a workspace admin how many people connected each one, and a member none", async () => {
    signedIn({ admin: true });
    answer({
      "GET /service-connections": { connections: [google, atlassian] },
      "GET /workspace/services": {
        services: [
          { slug: "google-workspace", connected_members: 3 },
          { slug: "atlassian", connected_members: 1 },
        ],
      },
    });
    renderPage();
    expect(await screen.findByLabelText("3 people connected")).toBeTruthy();
    expect(screen.getByLabelText("1 person connected")).toBeTruthy();
    expect(screen.getAllByText("Docs & Files").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Projects").length).toBeGreaterThan(0);

    cleanup();
    signedIn();
    const calls = answer({ "GET /service-connections": { connections: [google] } });
    renderPage();
    expect(await screen.findByText("Docs & Files")).toBeTruthy();
    expect(calls.map((call) => call.path)).not.toContain("/workspace/services");
  });

  it("still shows the catalogue when the counts can't be read, and says they are missing", async () => {
    signedIn({ admin: true });
    answer({
      "GET /service-connections": { connections: [google] },
      "GET /workspace/services": new Reply(500, { detail: "Database unavailable" }),
    });
    renderPage();

    expect(await screen.findByText(/couldn't be read: Database unavailable/)).toBeTruthy();
    expect(screen.getByText("Docs & Files")).toBeTruthy();
  });

  it("searches by name or category", async () => {
    signedIn();
    answer({ "GET /service-connections": { connections: [google, atlassian, datadog] } });
    renderPage();

    fireEvent.change(await screen.findByLabelText("Search connectors"), { target: { value: "observ" } });
    expect(screen.getByText("Datadog")).toBeTruthy();
    expect(screen.queryByText("Atlassian")).toBeNull();
  });

  it("offers a connector request on Discover only", async () => {
    signedIn();
    const open = vi.fn();
    vi.stubGlobal("open", open);
    answer({ "GET /service-connections": { connections: [atlassian] } });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Request a connector" }));
    expect(open).toHaveBeenCalledWith(
      "https://github.com/sandbox-quantum/switch/issues/new?template=connector_request.yml",
      "_blank",
      "noopener,noreferrer",
    );
    fireEvent.click(screen.getByRole("button", { name: "Yours" }));
    expect(screen.queryByRole("button", { name: "Request a connector" })).toBeNull();
  });

  it("opens a connector's page from its card", async () => {
    signedIn();
    answer({ "GET /service-connections": { connections: [atlassian] } });
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: /Atlassian/ }));
    expect(screen.getByTestId("where").textContent).toBe("/connectors/atlassian");
  });

  it("supports multi-select toggle filters, auto-reverts to All, and rescues hidden Stable/Beta matches", async () => {
    signedIn();
    const stripe = serviceConnection({
      slug: "stripe",
      name: "Stripe",
      category: "Payments",
      beta: true,
    });
    const zoom = serviceConnection({
      slug: "zoom",
      name: "Zoom",
      category: "Meetings",
      beta: true,
    });
    answer({ "GET /service-connections": { connections: [google, datadog, stripe, zoom, asana] } });
    renderPage();

    expect(await screen.findByText("Stripe")).toBeTruthy();
    const categories = screen.getByRole("group", { name: "Connector categories" });
    const docsBtn = within(categories).getByRole("button", { name: /^Docs & Files/ });
    const obsBtn = within(categories).getByRole("button", { name: /^Observability/ });

    // Multi-select two categories, then deselect both to auto-revert to All
    fireEvent.click(docsBtn);
    expect(screen.getByText("Google Workspace")).toBeTruthy();
    expect(screen.queryByText("Datadog")).toBeNull();
    fireEvent.click(obsBtn);
    expect(screen.getByText("Google Workspace")).toBeTruthy();
    expect(screen.getByText("Datadog")).toBeTruthy();
    expect(screen.queryByText("Stripe")).toBeNull();
    fireEvent.click(docsBtn);
    fireEvent.click(obsBtn);
    expect(within(categories).getByRole("button", { name: /^All/ }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText("Stripe")).toBeTruthy();

    // Pick Stable only from the top-toolbar dropdown; rescues searching for a beta connector
    fireEvent.click(screen.getByRole("button", { name: "Stability filter" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: /Stable only/ }));
    expect(screen.getByText("Google Workspace")).toBeTruthy();
    expect(screen.queryByText("Zoom")).toBeNull();

    fireEvent.change(screen.getByLabelText("Search connectors"), { target: { value: "zoom" } });
    expect(screen.getByText(/No stable matches/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Show beta result" }));
    expect(screen.getByText("Zoom")).toBeTruthy();

    // Clear search and pick Beta only from the dropdown; searching a stable connector keeps Beta only and shows rescue banner
    fireEvent.change(screen.getByLabelText("Search connectors"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Stability filter" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: /Beta only/ }));
    expect(screen.getByText("Stripe")).toBeTruthy();
    expect(screen.queryByText("Google Workspace")).toBeNull();
    fireEvent.change(screen.getByLabelText("Search connectors"), { target: { value: "google" } });
    expect(screen.getByText(/No beta matches/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Show stable result" }));
    expect(screen.getByText("Google Workspace")).toBeTruthy();
  });

  it("keeps category pills visible while a category filter is active and search narrows to one other category", async () => {
    signedIn();
    answer({ "GET /service-connections": { connections: [google, datadog] } });
    renderPage();

    expect(await screen.findByText("Google Workspace")).toBeTruthy();
    const categories = screen.getByRole("group", { name: "Connector categories" });
    fireEvent.click(within(categories).getByRole("button", { name: /^Docs & Files/ }));
    expect(screen.queryByText("Datadog")).toBeNull();

    // Searching for Datadog narrows the pool to 1 group (Observability), while Docs & Files is active.
    fireEvent.change(screen.getByLabelText("Search connectors"), { target: { value: "datadog" } });
    expect(screen.queryByText("Datadog")).toBeNull();
    const stillVisible = screen.getByRole("group", { name: "Connector categories" });
    fireEvent.click(within(stillVisible).getByRole("button", { name: /^Docs & Files/ }));
    expect(screen.getByText("Datadog")).toBeTruthy();
  });

  it("separates Meetings and Design into distinct category filters", async () => {
    signedIn();
    const gcal = serviceConnection({
      slug: "google-calendar",
      name: "Google Calendar",
      category: "Meetings",
    });
    const canva = serviceConnection({
      slug: "canva",
      name: "Canva",
      category: "Design",
    });
    answer({ "GET /service-connections": { connections: [gcal, canva] } });
    renderPage();

    expect(await screen.findByText("Google Calendar")).toBeTruthy();
    const categories = screen.getByRole("group", { name: "Connector categories" });
    const meetingsBtn = within(categories).getByRole("button", { name: /^Meetings\d/ });
    const designBtn = within(categories).getByRole("button", { name: /^Design\d/ });

    fireEvent.click(meetingsBtn);
    expect(screen.getByText("Google Calendar")).toBeTruthy();
    expect(screen.queryByText("Canva")).toBeNull();

    fireEvent.click(meetingsBtn);
    fireEvent.click(designBtn);
    expect(screen.getByText("Canva")).toBeTruthy();
    expect(screen.queryByText("Google Calendar")).toBeNull();
  });

  it("uses server-provided taxonomy, multi-category filtering, and search keywords", async () => {
    signedIn();
    const multi = serviceConnection({
      slug: "atlassian",
      name: "Atlassian",
      category: "Project management",
      categories: [
        { id: "projects", label: "Projects" },
        { id: "docs_files", label: "Docs & Files" },
      ],
      keywords: ["jira", "confluence", "wiki"],
    });
    const customDomain = serviceConnection({
      slug: "snyk",
      name: "Snyk",
      category: "Security",
      categories: [{ id: "security", label: "Security" }],
      keywords: ["vulnerabilities", "sast"],
    });
    answer({
      "GET /service-connections": {
        categories: [
          { id: "docs_files", label: "Docs & Files" },
          { id: "projects", label: "Projects" },
          { id: "security", label: "Security" },
        ],
        connections: [multi, customDomain],
      },
    });
    renderPage();

    expect(await screen.findByText("Snyk")).toBeTruthy();
    const categories = screen.getByRole("group", { name: "Connector categories" });
    // New backend category ("Security") renders dynamically without frontend hardcoding.
    const securityBtn = within(categories).getByRole("button", { name: /^Security1/ });
    const docsBtn = within(categories).getByRole("button", { name: /^Docs & Files1/ });
    const projectsBtn = within(categories).getByRole("button", { name: /^Projects1/ });

    // Multi-category connector appears under both its primary and secondary categories,
    // highlighting only the matched category label on the card.
    fireEvent.click(docsBtn);
    expect(screen.getByText("Atlassian")).toBeTruthy();
    expect(screen.queryByText("Snyk")).toBeNull();
    const atlassianCard = screen.getByRole("button", { name: /^Atlassian/ });
    expect(within(atlassianCard).getByText("Docs & Files").className).toContain("text-foreground-info");
    expect(within(atlassianCard).getByText("Projects").className).not.toContain("text-foreground-info");

    fireEvent.click(docsBtn);
    fireEvent.click(projectsBtn);
    expect(screen.getByText("Atlassian")).toBeTruthy();
    expect(screen.queryByText("Snyk")).toBeNull();
    expect(within(atlassianCard).getByText("Projects").className).toContain("text-foreground-info");
    expect(within(atlassianCard).getByText("Docs & Files").className).not.toContain("text-foreground-info");

    fireEvent.click(projectsBtn);
    fireEvent.click(securityBtn);
    expect(screen.getByText("Snyk")).toBeTruthy();
    expect(screen.queryByText("Atlassian")).toBeNull();

    // Reset filter and search by keyword ("wiki" -> Atlassian, "sast" -> Snyk).
    fireEvent.click(securityBtn);
    fireEvent.change(screen.getByLabelText("Search connectors"), { target: { value: "wiki" } });
    expect(screen.getByText("Atlassian")).toBeTruthy();
    expect(screen.queryByText("Snyk")).toBeNull();

    fireEvent.change(screen.getByLabelText("Search connectors"), { target: { value: "sast" } });
    expect(screen.getByText("Snyk")).toBeTruthy();
    expect(screen.queryByText("Atlassian")).toBeNull();
  });

  it("hides category pills for a single multi-category connector and respects card-carried label renames", async () => {
    signedIn();
    const multi = serviceConnection({
      slug: "atlassian",
      name: "Atlassian",
      category: "Project management",
      categories: [
        { id: "projects", label: "Work" },
        { id: "docs_files", label: "Docs & Files" },
      ],
    });
    const zoom = serviceConnection({
      slug: "zoom",
      name: "Zoom",
      category: "Meetings",
      categories: [{ id: "meetings", label: "Meetings" }],
    });

    // Only one connector -> no filter pill bar even though it spans 2 categories.
    answer({ "GET /service-connections": { connections: [multi] } });
    const first = renderPage();
    expect(await screen.findByText("Atlassian")).toBeTruthy();
    expect(screen.queryByRole("group", { name: "Connector categories" })).toBeNull();
    first.unmount();

    // Two connectors without root `categories`: card-carried rename ("Work") overrides legacy "Projects".
    answer({ "GET /service-connections": { connections: [multi, zoom] } });
    renderPage();
    expect(await screen.findByText("Zoom")).toBeTruthy();
    const categories = screen.getByRole("group", { name: "Connector categories" });
    expect(within(categories).getByRole("button", { name: /^Work1/ })).toBeTruthy();
    expect(within(categories).queryByRole("button", { name: /^Projects/ })).toBeNull();
  });
});

