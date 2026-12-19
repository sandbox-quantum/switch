import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "../../data/AuthContext";
import { capabilitiesOf } from "../../data/capabilities";
import { ALL_OFF, type FeatureFlags } from "../../data/featureFlags";
import { fetchWorkspaceDevices } from "../../data/management";
import type { ManagedAgent } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import { MANAGED_AGENTS_QUERY_KEY, buddyPresenceOf, useBuddyPending } from "./buddyPresence";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));
vi.mock("../../data/management", () => ({ fetchWorkspaceDevices: vi.fn() }));
vi.mock("../../data/clients", () => ({
  managementClient: { managedAgents: vi.fn() },
}));

const OFFERED: FeatureFlags = { ...ALL_OFF, hosted_agents: true, agent_management: true };

function agent(overrides: Partial<ManagedAgent>): ManagedAgent {
  return {
    agent_id: "a1",
    name: "helper",
    display_name: null,
    icon_url: null,
    description: "",
    controller_id: "c1",
    controller_state: "online",
    desired_state: "running",
    revision: 1,
    definition: {
      provider: "claude",
      model: null,
      instructions: "",
      auto_mode: false,
      auto_approve: false,
      directory: null,
      isolation: "shared",
      advanced_config: {},
    },
    status: null,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
    template: null,
    can_edit: true,
    can_delete: true,
    ...overrides,
  };
}

const BUDDY = agent({
  agent_id: "b1",
  name: "switch-buddy-ada",
  template: { id: "official:switch-buddy", key: "buddy" },
});

function signIn(features: FeatureFlags) {
  vi.mocked(useAuth).mockReturnValue({
    session: { user: { id: "u1", name: "Ada Lovelace", email: "ada@example.com", is_operator: false } },
    capabilities: capabilitiesOf(null, null, features),
  } as unknown as ReturnType<typeof useAuth>);
}

function withClient() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, wrapper };
}

describe("useBuddyPending", () => {
  beforeEach(() => {
    vi.mocked(managementClient.managedAgents).mockReset();
    signIn(OFFERED);
  });

  it("is loading while the person's agents are read", () => {
    vi.mocked(managementClient.managedAgents).mockReturnValue(new Promise(() => {}));
    const { result } = renderHook(() => useBuddyPending(), withClient());
    expect(result.current).toEqual({ state: "loading", buddy: null, expectedName: null, error: null });
  });

  it("is pending, with the name the buddy will have, when they have no buddy", async () => {
    vi.mocked(managementClient.managedAgents).mockResolvedValue([agent({})]);
    const { result } = renderHook(() => useBuddyPending(), withClient());
    await waitFor(() => expect(result.current.state).toBe("pending"));
    expect(result.current).toEqual({
      state: "pending",
      buddy: null,
      expectedName: "switch-buddy-ada-lovelace",
      error: null,
    });
  });

  it("is pending with no agents at all", async () => {
    vi.mocked(managementClient.managedAgents).mockResolvedValue([]);
    const { result } = renderHook(() => useBuddyPending(), withClient());
    await waitFor(() => expect(result.current.state).toBe("pending"));
  });

  it("is ready, with the buddy, when they have one", async () => {
    vi.mocked(managementClient.managedAgents).mockResolvedValue([agent({}), BUDDY]);
    const { result } = renderHook(() => useBuddyPending(), withClient());
    await waitFor(() => expect(result.current.state).toBe("ready"));
    expect(result.current).toEqual({ state: "ready", buddy: BUDDY, expectedName: null, error: null });
  });

  it.each([
    ["hosted agents off", { ...OFFERED, hosted_agents: false }],
    ["agent management off", { ...OFFERED, agent_management: false }],
    ["both off", ALL_OFF],
  ])("is unavailable, reading nothing, with %s", (_, features) => {
    signIn(features);
    const { result } = renderHook(() => useBuddyPending(), withClient());
    expect(result.current).toEqual({ state: "unavailable", buddy: null, expectedName: null, error: null });
    expect(managementClient.managedAgents).not.toHaveBeenCalled();
  });

  it("stays pending for them when another person in the workspace has a buddy", async () => {
    // An admin's workspace listing holds everyone's agents; the person's own list holds theirs alone.
    vi.mocked(fetchWorkspaceDevices).mockResolvedValue({
      devices: [],
      managed_agents: [{ ...BUDDY, agent_id: "grace-buddy", name: "switch-buddy-grace", owner_id: "u2" }],
    } as unknown as Awaited<ReturnType<typeof fetchWorkspaceDevices>>);
    vi.mocked(managementClient.managedAgents).mockResolvedValue([agent({})]);
    const { result } = renderHook(() => useBuddyPending(), withClient());
    await waitFor(() => expect(result.current.state).toBe("pending"));
    expect(result.current.expectedName).toBe("switch-buddy-ada-lovelace");
    expect(fetchWorkspaceDevices).not.toHaveBeenCalled();
  });

  it("says why when the agents cannot be read, never claiming the buddy is missing", async () => {
    vi.mocked(managementClient.managedAgents).mockRejectedValue(new Error("Switch is down"));
    const { result } = renderHook(() => useBuddyPending(), withClient());
    await waitFor(() => expect(result.current.state).toBe("error"));
    expect(result.current).toEqual({ state: "error", buddy: null, expectedName: null, error: "Switch is down" });
  });

  it("turns ready when the shared query is invalidated after the buddy is created", async () => {
    vi.mocked(managementClient.managedAgents).mockResolvedValue([]);
    const { client, wrapper } = withClient();
    const { result } = renderHook(() => useBuddyPending(), { wrapper });
    await waitFor(() => expect(result.current.state).toBe("pending"));
    vi.mocked(managementClient.managedAgents).mockResolvedValue([BUDDY]);
    await act(() => client.invalidateQueries({ queryKey: MANAGED_AGENTS_QUERY_KEY }));
    await waitFor(() => expect(result.current.state).toBe("ready"));
  });
});

describe("buddyPresenceOf", () => {
  const person = { name: "Ada", email: "ada@example.com" };

  it("keeps agents read before when a later read fails", () => {
    expect(
      buddyPresenceOf({ offered: true, agents: [BUDDY], error: new Error("later failure"), person }),
    ).toMatchObject({ state: "ready", buddy: BUDDY });
  });

  it("names the buddy plainly for nobody known", () => {
    expect(buddyPresenceOf({ offered: true, agents: [], error: null, person: null }).expectedName).toBe(
      "switch-buddy",
    );
  });
});
