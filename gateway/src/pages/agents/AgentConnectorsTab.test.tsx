import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ServiceConnection, ServiceGrants } from "../../data/api";
import { serviceConnection } from "../../test/serviceConnection";
import AgentConnectorsTab from "./AgentConnectorsTab";

type Call = { path: string; method: string; body: unknown };

function mockServer(
  grants: ServiceGrants | null,
  services: ServiceConnection[],
) {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const method = init?.method ?? "GET";
      calls.push({
        path,
        method,
        body: init?.body ? JSON.parse(String(init.body)) : null,
      });
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), { status });
      if (path === "/gateway/agents/a1/service-grants")
        return grants
          ? json(grants)
          : json({ detail: "Agent not found." }, 404);
      if (path === "/gateway/service-connections")
        return json({ connections: services });
      if (path === "/gateway/provider-connections/github")
        return json({ status: "not_connected", install_url: "" });
      if (
        path === "/gateway/agents/a1/service-grants/example" &&
        method === "PUT"
      )
        return json({ grant: {}, warning: null });
      if (
        path === "/gateway/agents/a1/service-grants/github/check" &&
        method === "POST"
      )
        return json({
          grant: grants?.grants.find((grant) => grant.service === "github"),
        });
      return json({ detail: "Not Found" }, 404);
    }),
  );
  return calls;
}

function renderTab() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <AgentConnectorsTab
          agentId="a1"
          agentName="helper"
          onAgentUpdated={vi.fn()}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe("AgentConnectorsTab", () => {
  it("lists a connected service as a card and turns it on from its drawer", async () => {
    const calls = mockServer({ grants: [], addressing_open: false }, [
      serviceConnection({ status: "active" }),
    ]);
    renderTab();

    fireEvent.click(await screen.findByRole("button", { name: /Example/ }));
    fireEvent.click(
      await screen.findByRole("switch", { name: "Example for helper" }),
    );

    await waitFor(() =>
      expect(calls).toContainEqual({
        path: "/gateway/agents/a1/service-grants/example",
        method: "PUT",
        body: { resources: {} },
      }),
    );
  });

  it("says why a service the workspace has switched off can't be turned on", async () => {
    mockServer({ grants: [], addressing_open: false }, [
      serviceConnection({ status: "active", workspace_enabled: false }),
    ]);
    renderTab();

    expect(
      await screen.findByText(/Example is not enabled in this workspace/),
    ).toBeTruthy();
  });

  it("marks a GitHub grant short of its repositories, and fixes it from its drawer", async () => {
    const calls = mockServer(
      {
        grants: [
          {
            service: "github",
            name: "GitHub",
            access: "read",
            tool_mode: "deny",
            tools: [],
            effective_tools: [],
            account_changed: false,
            resources: { installation_id: 7, repository_ids: [70, 71] },
            summary: "helper can read 2 repositories.",
            reach: {
              state: "partial",
              checked_at: null,
              repositories: [
                {
                  id: 70,
                  name: "example-org/project",
                  state: "ok",
                  reason: null,
                  fix_url: null,
                },
                {
                  id: 71,
                  name: "example-org/gone",
                  state: "missing",
                  reason: "unreachable",
                  fix_url: null,
                },
              ],
            },
          },
        ],
        addressing_open: false,
      },
      [
        serviceConnection({
          slug: "github",
          name: "GitHub",
          status: "active",
          pass_through: false,
        }),
      ],
    );
    renderTab();

    const card = await screen.findByRole("button", { name: /GitHub/ });
    expect(card.textContent).toContain("Partial access");
    fireEvent.click(card);
    expect(
      await screen.findByText("It reaches 1 of its 2 repositories."),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Fix access" }));
    expect(await screen.findByTestId("missing-repository-71")).toBeTruthy();
    await waitFor(() =>
      expect(
        calls.some(
          (call) =>
            call.path === "/gateway/agents/a1/service-grants/github/check",
        ),
      ).toBe(true),
    );
  });

  it("opens a not-connected service from its chip, with a way back to the agent", async () => {
    mockServer({ grants: [], addressing_open: false }, [
      serviceConnection({ status: "active", slug: "linear", name: "Linear" }),
      serviceConnection({ status: "not_connected" }),
    ]);
    function Opened() {
      const location = useLocation();
      return (
        <p>{`${location.pathname} back to ${JSON.stringify(location.state)}`}</p>
      );
    }
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/agents/a1?tab=connectors"]}>
          <Routes>
            <Route
              path="/agents/a1"
              element={
                <AgentConnectorsTab
                  agentId="a1"
                  agentName="helper"
                  onAgentUpdated={vi.fn()}
                />
              }
            />
            <Route path="/connectors/:connectorId" element={<Opened />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const chips = await screen.findByRole("list", { name: "Not connected" });
    fireEvent.click(within(chips).getByRole("button", { name: "Example" }));

    expect(
      await screen.findByText(
        '/connectors/example back to {"back":{"label":"helper","to":"/agents/a1?tab=connectors"}}',
      ),
    ).toBeTruthy();
  });

  it("opens a connection made at Read on its page, to sign in again at Read and write", async () => {
    mockServer(
      {
        grants: [
          {
            service: "example",
            name: "Example",
            access: "read",
            tool_mode: "deny",
            tools: [],
            effective_tools: [],
            account_changed: false,
            resources: {},
            reach: null,
            summary: "On.",
          },
        ],
        addressing_open: false,
      },
      [
        serviceConnection({
          status: "active",
          consent: "read",
          connect_levels: ["read", "write"],
        }),
      ],
    );
    function Opened() {
      const location = useLocation();
      return (
        <p>{`${location.pathname} with ${JSON.stringify(location.state)}`}</p>
      );
    }
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/agents/a1?tab=connectors"]}>
          <Routes>
            <Route
              path="/agents/a1"
              element={
                <AgentConnectorsTab
                  agentId="a1"
                  agentName="helper"
                  onAgentUpdated={vi.fn()}
                />
              }
            />
            <Route path="/connectors/:connectorId" element={<Opened />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    fireEvent.click(await screen.findByRole("button", { name: /Example/ }));
    const drawer = await screen.findByRole("dialog", { name: "Example" });
    expect(drawer.textContent).toContain(
      "Your Example connection allows only Read.",
    );
    fireEvent.click(
      within(drawer).getByRole("button", {
        name: "Reconnect with Read and write",
      }),
    );

    expect(
      await screen.findByText(
        '/connectors/example with {"back":{"label":"helper","to":"/agents/a1?tab=connectors"},"raise":true}',
      ),
    ).toBeTruthy();
    expect(
      JSON.parse(
        sessionStorage.getItem("switch.agent-connections.followed-chip") ??
          "{}",
      ),
    ).toMatchObject({ agent: "a1", slug: "example" });
  });

  it("opens no drawer for a service followed from the tab long ago", async () => {
    mockServer({ grants: [], addressing_open: false }, [
      serviceConnection({ status: "active" }),
    ]);
    sessionStorage.setItem(
      "switch.agent-connections.followed-chip",
      JSON.stringify({
        agent: "a1",
        slug: "example",
        at: Date.now() - 11 * 60 * 1000,
      }),
    );
    renderTab();

    await screen.findByRole("button", { name: /Example/ });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(
      sessionStorage.getItem("switch.agent-connections.followed-chip"),
    ).toBeNull();
  });

  it("keeps a followed service until it is a card, then opens its drawer", async () => {
    let connected = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input);
        const json = (body: unknown) => new Response(JSON.stringify(body));
        if (path === "/gateway/agents/a1/service-grants")
          return json({ grants: [], addressing_open: false });
        if (path === "/gateway/service-connections")
          return json({
            connections: [
              serviceConnection({
                status: "active",
                slug: "linear",
                name: "Linear",
              }),
              serviceConnection({
                status: connected ? "active" : "not_connected",
              }),
            ],
          });
        return new Response(JSON.stringify({ detail: "Not Found" }), {
          status: 404,
        });
      }),
    );
    sessionStorage.setItem(
      "switch.agent-connections.followed-chip",
      JSON.stringify({ agent: "a1", slug: "example", at: Date.now() }),
    );
    // The list read before connecting it leaves it kept.
    renderTab();
    await screen.findByRole("list", { name: "Not connected" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(
      sessionStorage.getItem("switch.agent-connections.followed-chip"),
    ).not.toBeNull();
    cleanup();

    connected = true;
    renderTab();
    expect(
      (await screen.findByRole("dialog", { name: "Example" })).textContent,
    ).toContain("Example");
    expect(
      sessionStorage.getItem("switch.agent-connections.followed-chip"),
    ).toBeNull();
  });

  it("shows nothing of another person's agent", async () => {
    const calls = mockServer(null, []);
    renderTab();

    await waitFor(() =>
      expect(screen.queryByText(/Loading service access/)).toBeNull(),
    );
    expect(screen.getByRole("heading", { name: "Connectors" })).toBeTruthy();
    expect(
      calls.some((call) => call.path === "/gateway/service-connections"),
    ).toBe(false);
  });
});
