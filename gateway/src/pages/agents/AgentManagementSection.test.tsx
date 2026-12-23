import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AgentDetail } from "@switch-console/switch-client/contracts/agents";
import { useAuth } from "../../data/AuthContext";
import AgentManagementSection from "./AgentManagementSection";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

const agent: AgentDetail = {
  id: "a1",
  name: "helper",
  display_name: null,
  description: "Helps",
  connector_type: "claude_code",
  connection_model: "auto_session",
  tool_count: 0,
  model_count: 0,
  owner_id: "u1",
  owner_name: "ada",
  oauth_client_id: null,
  created_at: "2026-10-01T00:00:00Z",
  parent_agent_id: null,
  known_agent_type: null,
  known_agent_options: null,
  agent_type: "auto_session",
  integration_profile: {},
  tools: [],
  models: [],
  rooms: [],
  sessions: [],
  children: [],
  addressing_policy: null,
  can_manage_agents: false,
  can_manage: true,
  can_rename: true,
  can_edit_options: true,
  can_transfer: true,
  can_delete: true,
  transfer_blocked_reason: null,
  suspension: null,
  can_change_manage_agents: true,
  can_widen_addressing: true,
  can_grant_services: true,
};

type Call = { path: string; method: string; body: unknown };

function mockServer({ management }: { management: boolean }) {
  vi.mocked(useAuth).mockReturnValue({
    capabilities: { features: { agent_management: management } },
  } as ReturnType<typeof useAuth>);
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const method = init?.method ?? "GET";
      calls.push({ path, method, body: init?.body ? JSON.parse(String(init.body)) : null });
      if (path === "/gateway/agents/a1/can-manage-agents" && method === "PUT")
        return new Response(JSON.stringify({ ...agent, can_manage_agents: true }), {
          status: 200,
        });
      return new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 });
    }),
  );
  return calls;
}

describe("AgentManagementSection", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("lets the owner turn on 'can manage agents'", async () => {
    const calls = mockServer({ management: true });
    const onUpdated = vi.fn();
    render(<AgentManagementSection agent={agent} ownedByViewer canEdit onUpdated={onUpdated} />);
    const toggle = await screen.findByRole("switch", { name: "Can manage agents" });
    expect((toggle as HTMLInputElement).checked).toBe(false);
    expect(screen.getByText(/Lets this agent see your devices and managed agents/)).toBeTruthy();
    fireEvent.click(toggle);
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(calls.find((c) => c.method === "PUT")).toEqual({
      path: "/gateway/agents/a1/can-manage-agents",
      method: "PUT",
      body: { enabled: true },
    });
  });

  it("shows the setting to anyone else without letting them change it", async () => {
    mockServer({ management: true });
    render(
      <AgentManagementSection
        agent={{ ...agent, can_manage_agents: true }}
        ownedByViewer={false}
        canEdit={false}
        onUpdated={() => {}}
      />,
    );
    const toggle = await screen.findByRole("switch", { name: "Can manage agents" });
    expect((toggle as HTMLInputElement).checked).toBe(true);
    expect((toggle as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByText(/Only the agent's owner can change this/)).toBeTruthy();
    expect(
      screen.getByText(
        /Lets this agent see its owner's devices and managed agents, and create new agents that run on its owner's devices and belong to its owner\./,
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/your devices/)).toBeNull();
  });

  it("is not shown where agent management does not run", () => {
    const calls = mockServer({ management: false });
    render(<AgentManagementSection agent={agent} ownedByViewer canEdit onUpdated={() => {}} />);
    expect(screen.queryByText("Can manage agents")).toBeNull();
    expect(calls).toEqual([]);
  });
});
