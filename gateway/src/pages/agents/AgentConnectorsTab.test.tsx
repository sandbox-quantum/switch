import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ServiceConnection, ServiceGrants } from "../../data/api";
import { serviceConnection } from "../../test/serviceConnection";
import AgentConnectorsTab from "./AgentConnectorsTab";

type Call = { path: string; method: string; body: unknown };

function mockServer(grants: ServiceGrants | null, services: ServiceConnection[]) {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const method = init?.method ?? "GET";
      calls.push({ path, method, body: init?.body ? JSON.parse(String(init.body)) : null });
      const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
      if (path === "/gateway/agents/a1/service-grants")
        return grants ? json(grants) : json({ detail: "Agent not found." }, 404);
      if (path === "/gateway/service-connections") return json({ connections: services });
      if (path === "/gateway/provider-connections/github") return json({ status: "not_connected", install_url: "" });
      if (path === "/gateway/agents/a1/service-grants/example" && method === "PUT")
        return json({ grant: {}, warning: null });
      return json({ detail: "Not Found" }, 404);
    }),
  );
  return calls;
}

function renderTab() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <AgentConnectorsTab agentId="a1" agentName="helper" onAgentUpdated={vi.fn()} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("AgentConnectorsTab", () => {
  it("lists a connected service as a card and turns it on from its drawer", async () => {
    const calls = mockServer({ grants: [], addressing_open: false }, [
      serviceConnection({ status: "active" }),
    ]);
    renderTab();

    fireEvent.click(await screen.findByRole("button", { name: /Example/ }));
    fireEvent.click(await screen.findByRole("switch", { name: "Example for helper" }));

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

    expect(await screen.findByText(/Example is not enabled in this workspace/)).toBeTruthy();
  });

  it("shows nothing of another person's agent", async () => {
    const calls = mockServer(null, []);
    renderTab();

    await waitFor(() => expect(screen.queryByText(/Loading service access/)).toBeNull());
    expect(screen.getByRole("heading", { name: "Connectors" })).toBeTruthy();
    expect(calls.some((call) => call.path === "/gateway/service-connections")).toBe(false);
  });
});
