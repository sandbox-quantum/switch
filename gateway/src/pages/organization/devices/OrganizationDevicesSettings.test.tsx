import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "../../../data/AuthContext";
import type {
  OrganizationDevices,
  WorkspaceDevice,
  WorkspaceManagedAgent,
} from "@switch-console/switch-client/contracts/management";
import type { CloudMachine } from "@switch-console/switch-client/contracts/cloud-machines";
import { answerFetch } from "../../../test/answerFetch";
import { providersQueryClient } from "../../ai-providers/DeviceProviders";
import OrganizationDevicesSettings from "./OrganizationDevicesSettings";
import { servedProvider } from "../../../test/servedProviders";

vi.mock("../../../components/DataTable", () => import("../../../test/FakeDataTable"));
vi.mock("../../../data/AuthContext", () => ({ useAuth: vi.fn() }));

function hostedAgents(on: boolean) {
  vi.mocked(useAuth).mockReturnValue({
    capabilities: { features: { agent_management: true, hosted_agents: on, switch_cloud: false } },
  } as unknown as ReturnType<typeof useAuth>);
}

/** The viewer's own cloud machine, asleep after going idle, enrolled as `controllerId`. */
function asleepMachine(controllerId: string): CloudMachine {
  return {
    machine_id: "m1",
    state: "stopped",
    desired_state: "stopped",
    stop_reason: "idle",
    stopped_by_admin: false,
    sleeping: true,
    revision: 2,
    instance_type: null,
    error: null,
    error_code: null,
    retain_until: null,
    heartbeat_at: null,
    disk: null,
    memory: null,
    agents: ["scout"],
    controller_id: controllerId,
    backend: "box",
    start: null,
  };
}

const CORE = { workspace_id: "w1", workspace_name: "Core" };
const LAB = { workspace_id: "w2", workspace_name: "Lab" };

function device(id: string, extra: Partial<WorkspaceDevice> = {}): WorkspaceDevice {
  return {
    id,
    name: id,
    description: null,
    kind: "console",
    type: "computer",
    platform: { os: "macos", arch: "arm64", os_version: "15" },
    version: "0.9.14",
    state: "online",
    last_seen_at: "2026-11-12T10:00:00Z",
    created_at: "2026-11-01T10:00:00Z",
    owner_id: "u2",
    owner_name: "Grace",
    providers: ["claude"],
    agents_total: 1,
    agents_running: 1,
    connection: { connected_at: "2026-11-12T09:00:00Z", disconnected_at: null, disconnect_reason: null },
    release: null,
    update: null,
    updated_by_console: true,
    provider_reports: [
      {
        provider: "claude",
        installed: true,
        version: "2.0.1",
        auth: "ok",
        auth_source: "local",
        checked_at: "2026-11-12T10:00:00Z",
      },
    ],
    can_edit: false,
    can_recheck: false,
    can_remove: true,
    cloud_rest: null,
    ...extra,
  };
}

function managed(id: string, extra: Partial<WorkspaceManagedAgent> = {}): WorkspaceManagedAgent {
  return {
    agent_id: id,
    name: id,
    display_name: null,
    provider: "claude",
    controller_id: "lab-box",
    controller_name: "lab-box",
    controller_kind: "console",
    controller_state: "online",
    desired_state: "running",
    process: "running",
    process_reason: null,
    process_detail: null,
    updating: false,
    owner_id: "u2",
    owner_name: "Grace",
    can_edit: false,
    can_delete: true,
    ...extra,
  };
}

function serve(data: OrganizationDevices) {
  return answerFetch({
    "GET /organizations/current/devices": [200, data],
    "GET /management/providers": [200, { providers: [servedProvider("claude", "Claude Code")] }],
    "DELETE /organizations/current/workspaces/w2/devices/lab-box": [200, { ok: true }],
    "DELETE /organizations/current/workspaces/w2/managed-agents/scout": [200, { ok: true }],
  });
}

async function menuOf(rowId: string, name: string): Promise<string[]> {
  fireEvent.click(within(await screen.findByTestId(`row-${rowId}`)).getByRole("button", { name: `Actions for ${name}` }));
  return within(await screen.findByRole("menu"))
    .getAllByRole("menuitem")
    .map((item) => item.textContent ?? "");
}

describe("OrganizationDevicesSettings", () => {
  beforeEach(() => hostedAgents(false));

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    providersQueryClient.clear();
  });

  it("shows the viewer's own sleeping cloud device and its agent asleep, and anyone else's offline device as offline", async () => {
    hostedAgents(true);
    const cloudOffline = {
      type: "cloud" as const,
      kind: "ec2" as const,
      state: "offline" as const,
      can_remove: false,
      connection: {
        connected_at: "2026-11-12T09:00:00Z",
        disconnected_at: "2026-11-12T09:30:00Z",
        disconnect_reason: "socket_closed",
      },
    };
    answerFetch({
      "GET /organizations/current/devices": [
        200,
        {
          devices: [
            { ...device("my-cloud", cloudOffline), ...CORE },
            { ...device("their-cloud", cloudOffline), ...LAB },
          ],
          managed_agents: [
            { ...managed("scout", { controller_id: "my-cloud", controller_kind: "ec2", controller_state: "offline" }), ...CORE },
            { ...managed("ranger", { controller_id: "their-cloud", controller_kind: "ec2", controller_state: "offline" }), ...LAB },
          ],
        },
      ],
      "GET /management/providers": [200, { providers: [] }],
      "GET /hosted-machines": [200, { available: true, machines: [asleepMachine("my-cloud")] }],
    });
    render(<OrganizationDevicesSettings organizationName="Acme" />);

    expect(await within(await screen.findByTestId("row-my-cloud")).findByText("Asleep")).toBeTruthy();
    expect(within(screen.getByTestId("row-my-cloud")).queryByText("Offline")).toBeNull();
    expect(within(screen.getByTestId("row-their-cloud")).getByText("Offline")).toBeTruthy();
    expect(within(screen.getByTestId("row-scout")).getByText("asleep")).toBeTruthy();
    expect(within(screen.getByTestId("row-ranger")).getByText("device offline")).toBeTruthy();
  });

  it("shows another person's sleeping and put-away boxes, and their agents, asleep in grey from the list itself", async () => {
    hostedAgents(true);
    const cloudOffline = { type: "cloud" as const, kind: "ec2" as const, state: "offline" as const, can_remove: false };
    const resting = {
      state: "stopped" as const,
      desired_state: "stopped" as const,
      sleeping: true,
      stopped_by_admin: false,
      error_code: null,
      retain_until: null,
      backend: "box" as const,
      start: null,
    };
    const putAway = { ...resting, state: "retained" as const, desired_state: "retained" as const, sleeping: false };
    answerFetch({
      "GET /organizations/current/devices": [
        200,
        {
          devices: [
            { ...device("grace-cloud", { ...cloudOffline, cloud_rest: resting }), ...LAB },
            { ...device("alan-cloud", { ...cloudOffline, owner_id: "u3", owner_name: "Alan", cloud_rest: putAway }), ...CORE },
          ],
          managed_agents: [
            {
              ...managed("ranger", { controller_id: "grace-cloud", controller_kind: "ec2", controller_state: "offline" }),
              ...LAB,
            },
            {
              ...managed("scout", { controller_id: "alan-cloud", controller_kind: "ec2", controller_state: "offline" }),
              ...CORE,
            },
          ],
        },
      ],
      "GET /management/providers": [200, { providers: [] }],
      "GET /hosted-machines": [200, { available: true, machines: [] }],
    });
    render(<OrganizationDevicesSettings organizationName="Acme" />);

    const sleeping = await within(await screen.findByTestId("row-grace-cloud")).findByText("Asleep");
    expect(sleeping.closest(".MuiChip-root")?.className).toContain("MuiChip-colorDefault");
    expect(within(screen.getByTestId("row-grace-cloud")).queryByText("Offline")).toBeNull();
    const away = within(screen.getByTestId("row-alan-cloud")).getByText("Asleep");
    expect(away.closest(".MuiChip-root")?.className).toContain("MuiChip-colorDefault");
    const ranger = within(screen.getByTestId("row-ranger")).getByText("asleep");
    expect(ranger.closest(".MuiChip-root")?.className).toContain("MuiChip-colorDefault");
    expect(within(screen.getByTestId("row-scout")).getByText("asleep")).toBeTruthy();
    expect(within(screen.getByTestId("row-ranger")).queryByText("device offline")).toBeNull();
  });

  it("lists every workspace's devices and agents with the workspace each is in", async () => {
    serve({
      devices: [{ ...device("laptop"), ...CORE }, { ...device("lab-box"), ...LAB }],
      managed_agents: [{ ...managed("scout"), ...LAB }],
    });
    render(<OrganizationDevicesSettings organizationName="Acme" />);

    expect(await screen.findByText("Computers running an agents controller across Acme.")).toBeTruthy();
    expect(within(await screen.findByTestId("row-laptop")).getByText("Core")).toBeTruthy();
    expect(within(screen.getByTestId("row-lab-box")).getByText("Lab")).toBeTruthy();
    expect(within(screen.getByTestId("row-scout")).getByText("Lab")).toBeTruthy();
    // Only what an admin of the workspace does: what the owner does stays on
    // the workspace's own page.
    expect(await menuOf("lab-box", "lab-box")).toEqual(["Details", "Remove"]);
  });

  it("removes a device in its own workspace, saying whose and where", async () => {
    const calls = serve({ devices: [{ ...device("lab-box"), ...LAB }], managed_agents: [] });
    render(<OrganizationDevicesSettings organizationName="Acme" />);

    await menuOf("lab-box", "lab-box");
    fireEvent.click(screen.getByRole("menuitem", { name: /Remove/ }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/Grace's device lab-box, in Lab, stops running agents/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));

    expect(await screen.findByText("Removed lab-box.")).toBeTruthy();
    expect(
      calls.some((call) => call.method === "DELETE" && call.path === "/organizations/current/workspaces/w2/devices/lab-box"),
    ).toBe(true);
  });

  it("stops managing an agent in its own workspace", async () => {
    const calls = serve({ devices: [], managed_agents: [{ ...managed("scout"), ...LAB }] });
    render(<OrganizationDevicesSettings organizationName="Acme" />);

    expect(await menuOf("scout", "scout")).toEqual(["Stop managing"]);
    fireEvent.click(screen.getByRole("menuitem", { name: /Stop managing/ }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/Stop managing scout, in Lab\?/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Stop managing" }));

    expect(await screen.findByText("Stopped managing scout.")).toBeTruthy();
    expect(
      calls.some(
        (call) => call.method === "DELETE" && call.path === "/organizations/current/workspaces/w2/managed-agents/scout",
      ),
    ).toBe(true);
  });

  it("says a cloud device is Switch's to remove", async () => {
    serve({
      devices: [{ ...device("cloud-1", { type: "cloud", kind: "ec2", can_remove: false }), ...CORE }],
      managed_agents: [],
    });
    render(<OrganizationDevicesSettings organizationName="Acme" />);

    expect(await menuOf("cloud-1", "cloud-1")).toEqual(["Details", "RemoveSwitch manages cloud devices."]);
  });

  it.each([
    ["0.3.0", "0.4.0", false, "Version: 0.3.0 · Update available (0.4.0)"],
    [null, null, false, "Version: Update available"],
    [null, null, true, "Version: Latest"],
  ] as const)("shows an admin a cloud device's version (%s, %s, up to date %s) in its details, with no button", async (current, target, upToDate, line) => {
    serve({
      devices: [
        {
          ...device("cloud-1", { type: "cloud", kind: "ec2", can_remove: false }),
          ...CORE,
          cloud_version: {
            current,
            target,
            up_to_date: upToDate,
            on_hold: false,
            update_available: !upToDate,
            can_update: false,
            busy_agents: 0,
            update: null,
          },
        },
      ],
      managed_agents: [],
    });
    render(<OrganizationDevicesSettings organizationName="Acme" />);

    fireEvent.click(within(await screen.findByTestId("row-cloud-1")).getByRole("button", { name: "Actions for cloud-1" }));
    fireEvent.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: "Details" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByTestId("cloud-update").textContent).toBe(line);
    expect(within(dialog).queryByRole("button", { name: "Update now" })).toBeNull();
  });

  it("shows why the list could not load, with a retry", async () => {
    answerFetch({
      "GET /organizations/current/devices": [403, { detail: "Organization admin access required" }],
      "GET /management/providers": [200, { providers: [] }],
    });
    render(<OrganizationDevicesSettings organizationName="Acme" />);

    expect(await screen.findByText(/Couldn't load the devices: Organization admin access required/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });
});
