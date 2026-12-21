import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "../../data/AuthContext";
import { capabilitiesOf } from "../../data/capabilities";
import { ALL_OFF, type FeatureFlags } from "../../data/featureFlags";
import type { Controller, ManagedAgent, ProviderInfo, ProviderStatus } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import { ensureCloudMachine, fetchHostedMachines } from "./onboarding";
import { type CloudDeviceReport, readyProviderOf, signedIn, useReadyProvider } from "./readyProvider";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));
vi.mock("../../data/clients", () => ({
  managementClient: { controllers: vi.fn(), managedAgents: vi.fn(), providers: vi.fn() },
}));
vi.mock("./onboarding", () => ({
  ensureCloudMachine: vi.fn(),
  fetchHostedMachines: vi.fn(),
}));

const OFFERED: FeatureFlags = { ...ALL_OFF, hosted_agents: true, agent_management: true };

const PROVIDERS: ProviderInfo[] = [
  { id: "codex", label: "Codex" },
  { id: "claude", label: "Claude Code" },
  { id: "cursor", label: "Cursor" },
] as ProviderInfo[];

function status(provider: string, overrides: Partial<ProviderStatus> = {}): ProviderStatus {
  return {
    provider,
    installed: true,
    version: "1.0.0",
    auth: "ok",
    auth_source: "sealed",
    checked_at: "2026-12-01T00:00:00Z",
    ...overrides,
  };
}

function controller(providers: ProviderStatus[] | null): Controller {
  return {
    id: "c1",
    name: "Switch Cloud",
    state: "online",
    status: providers === null ? null : { providers },
  } as unknown as Controller;
}

function agent(provider: string, updatedAt: string, controllerId = "c1"): ManagedAgent {
  return {
    agent_id: `${provider}-${updatedAt}`,
    name: `${provider}-agent`,
    controller_id: controllerId,
    definition: { provider },
    updated_at: updatedAt,
  } as unknown as ManagedAgent;
}

function report(providers: ProviderStatus[] | null): CloudDeviceReport {
  return { hasDevice: true, controller: controller(providers), providers: PROVIDERS };
}

describe("signedIn", () => {
  it("is a provider the device reports installed and signed in", () => {
    expect(signedIn(controller([status("claude")]), "claude")).toBe(true);
    expect(signedIn(controller([status("claude", { auth: "expired" })]), "claude")).toBe(false);
    expect(signedIn(controller([status("claude", { installed: false })]), "claude")).toBe(false);
    expect(signedIn(controller([status("codex")]), "claude")).toBe(false);
    expect(signedIn(controller(null), "claude")).toBe(false);
    expect(signedIn(null, "claude")).toBe(false);
  });
});

describe("readyProviderOf", () => {
  it("is none with nothing signed in", () => {
    expect(readyProviderOf(report([status("claude", { auth: "missing" })]), [])).toEqual({
      state: "none",
      provider: null,
    });
  });

  it("is none with no Switch Cloud device", () => {
    expect(readyProviderOf({ hasDevice: false, controller: null, providers: [] }, [])).toEqual({
      state: "none",
      provider: null,
    });
  });

  it("is the one signed in, named as Switch lists it", () => {
    expect(readyProviderOf(report([status("codex"), status("claude", { auth: "expired" })]), [])).toEqual({
      state: "ready",
      provider: { id: "codex", label: "Codex" },
    });
  });

  it("of several, prefers the order every Switch Cloud device installs them in", () => {
    expect(readyProviderOf(report([status("cursor"), status("codex"), status("claude")]), [])).toEqual({
      state: "ready",
      provider: { id: "claude", label: "Claude Code" },
    });
  });

  it("of several, prefers the one the person's agents on the device used last", () => {
    const agents = [
      agent("claude", "2026-12-01T00:00:00Z"),
      agent("cursor", "2026-12-05T00:00:00Z"),
      agent("codex", "2026-12-09T00:00:00Z", "another-device"),
    ];
    expect(readyProviderOf(report([status("claude"), status("codex"), status("cursor")]), agents)).toEqual({
      state: "ready",
      provider: { id: "cursor", label: "Cursor" },
    });
  });

  it("ignores a provider the person's agents used that is no longer signed in", () => {
    const agents = [agent("cursor", "2026-12-05T00:00:00Z")];
    expect(
      readyProviderOf(report([status("codex"), status("cursor", { auth: "expired" })]), agents).provider,
    ).toEqual({ id: "codex", label: "Codex" });
  });

  it("is unknown while the device has not reported, or has not enrolled", () => {
    expect(readyProviderOf(report(null), [])).toEqual({ state: "unknown", provider: null });
    expect(readyProviderOf({ hasDevice: true, controller: null, providers: PROVIDERS }, [])).toEqual({
      state: "unknown",
      provider: null,
    });
  });
});

describe("useReadyProvider", () => {
  function signIn(features: FeatureFlags) {
    vi.mocked(useAuth).mockReturnValue({
      session: { user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false } },
      capabilities: capabilitiesOf(null, null, features),
    } as unknown as ReturnType<typeof useAuth>);
  }

  function wrapper({ children }: { children: ReactNode }) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  beforeEach(() => {
    vi.resetAllMocks();
    signIn(OFFERED);
    vi.mocked(fetchHostedMachines).mockResolvedValue({
      available: true,
      machines: [{ machine_id: "m1", controller_id: "c1" }],
    } as unknown as Awaited<ReturnType<typeof fetchHostedMachines>>);
    vi.mocked(managementClient.providers).mockResolvedValue(PROVIDERS);
    vi.mocked(managementClient.managedAgents).mockResolvedValue([]);
  });

  it("is loading while the device is read", () => {
    vi.mocked(fetchHostedMachines).mockReturnValue(new Promise(() => {}));
    const { result } = renderHook(() => useReadyProvider(), { wrapper });
    expect(result.current).toEqual({ state: "loading", provider: null });
  });

  it("is the provider signed in on the person's device, without claiming or waking it", async () => {
    vi.mocked(managementClient.controllers).mockResolvedValue([
      { ...controller([status("claude")]), id: "other" },
      controller([status("codex")]),
    ]);
    const { result } = renderHook(() => useReadyProvider(), { wrapper });
    await waitFor(() => expect(result.current.state).toBe("ready"));
    expect(result.current.provider).toEqual({ id: "codex", label: "Codex" });
    expect(ensureCloudMachine).not.toHaveBeenCalled();
  });

  it("is none with no device in the workspace", async () => {
    vi.mocked(fetchHostedMachines).mockResolvedValue({ available: true, machines: [] });
    const { result } = renderHook(() => useReadyProvider(), { wrapper });
    await waitFor(() => expect(result.current.state).toBe("none"));
    expect(managementClient.controllers).not.toHaveBeenCalled();
  });

  it("is unknown when the device cannot be read", async () => {
    vi.mocked(managementClient.controllers).mockRejectedValue(new Error("Switch is down"));
    const { result } = renderHook(() => useReadyProvider(), { wrapper });
    await waitFor(() => expect(result.current.state).toBe("unknown"));
    expect(result.current.provider).toBeNull();
  });

  it("falls back to the install order when the person's agents cannot be read", async () => {
    vi.mocked(managementClient.controllers).mockResolvedValue([controller([status("codex"), status("claude")])]);
    vi.mocked(managementClient.managedAgents).mockRejectedValue(new Error("Switch is down"));
    const { result } = renderHook(() => useReadyProvider(), { wrapper });
    await waitFor(() => expect(result.current.state).toBe("ready"));
    expect(result.current.provider).toEqual({ id: "claude", label: "Claude Code" });
  });

  it("is none, reading nothing, where Switch does not offer buddy setup", () => {
    signIn({ ...OFFERED, hosted_agents: false });
    const { result } = renderHook(() => useReadyProvider(), { wrapper });
    expect(result.current).toEqual({ state: "none", provider: null });
    expect(fetchHostedMachines).not.toHaveBeenCalled();
    expect(managementClient.managedAgents).not.toHaveBeenCalled();
  });
});
