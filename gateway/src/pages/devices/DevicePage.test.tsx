import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { signedInAs } from "../../test/signedIn";
import { providersQueryClient } from "../ai-providers/DeviceProviders";
import DevicePage from "./DevicePage";
import { THEIRS, cloud, device, managed, serve } from "./testFixtures";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

function Where() {
  return <p>At {useLocation().pathname}</p>;
}

function renderAt(deviceId: string) {
  return render(
    <MemoryRouter initialEntries={[`/settings/devices/${deviceId}`]}>
      <Routes>
        <Route path="/settings/devices/:deviceId" element={<DevicePage />} />
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("DevicePage", () => {
  afterEach(() => {
    cleanup();
    providersQueryClient.clear();
    vi.unstubAllGlobals();
  });

  it("shows your own device as Switch Console does: its notices, cards, agents and providers", async () => {
    signedInAs("member");
    serve(
      [
        device("laptop", {
          kind: "daemon",
          description: "The CI runner",
          updated_by_console: false,
          version: "0.30.0",
          release: { wanted: "0.31.0", running: "0.30.0", current: false },
        }),
      ],
      [managed("helper")],
    );
    renderAt("laptop");

    expect(await screen.findByRole("heading", { name: "laptop" })).toBeTruthy();
    expect(screen.getByText("Ada · The CI runner")).toBeTruthy();
    expect(screen.getAllByText("Standalone device").length).toBeGreaterThan(0);
    expect(screen.getByText("Controller: behind")).toBeTruthy();
    expect(screen.getByText("Takes logins")).toBeTruthy();
    expect(screen.getByText("Agents · 1")).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Recheck Claude Code on laptop" })).toBeTruthy();
    expect(screen.getByText("100.0 GB free of 500.0 GB")).toBeTruthy();

    fireEvent.click(screen.getByText("helper").closest("button") as HTMLElement);
    expect(await screen.findByText("At /chats/agents/helper")).toBeTruthy();
  });

  it("asks your own device to restart its controller", async () => {
    signedInAs("member");
    const calls = serve([device("laptop")]);
    renderAt("laptop");

    fireEvent.click(await screen.findByRole("button", { name: /Restart controller/ }));

    expect(await screen.findByText("Asked laptop to restart. Its agents come back with it.")).toBeTruthy();
    const asked = calls.filter((call) => call.method === "POST" && call.path === "/management/operations");
    expect(asked.map((call) => call.body)).toEqual([
      { controller_id: "laptop", agent_id: null, kind: "controller.restart", params: {} },
    ]);
  });

  it("says an offline device went when Switch restarted, and holds Restart until it is back", async () => {
    signedInAs("member");
    serve([
      device("laptop", {
        state: "offline",
        connection: {
          connected_at: "2026-11-12T09:00:00Z",
          disconnected_at: "2026-11-12T10:00:00Z",
          disconnect_reason: "server_shutdown",
        },
      }),
    ]);
    renderAt("laptop");

    expect(await screen.findByText(/Switch restarted\. The agents placed on it do not run until it is back\./)).toBeTruthy();
    const restart = screen.getByRole("button", { name: /Restart controller/ }) as HTMLButtonElement;
    expect(restart.disabled).toBe(true);
    expect(restart.title).toBe("laptop is offline.");
  });

  it("renames your own device", async () => {
    signedInAs("member");
    serve([device("laptop")]);
    renderAt("laptop");

    fireEvent.click(await screen.findByRole("button", { name: /Rename/ }));
    expect(await screen.findByRole("dialog")).toBeTruthy();
    expect(screen.getByDisplayValue("laptop")).toBeTruthy();
  });

  it("shows an admin someone else's device to read and remove, and goes back to Devices once it is", async () => {
    signedInAs("admin");
    const calls = serve([THEIRS]);
    renderAt("grace-laptop");

    expect(await screen.findByText(/Only Grace can sign in to its providers or recheck them\./)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Rename/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Restart controller/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Recheck/ })).toBeNull();
    expect(screen.getByText("Signed in")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Remove/ }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/Grace's device grace-laptop stops running agents/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));

    expect(await screen.findByText("At /settings/devices")).toBeTruthy();
    expect(calls.some((call) => call.method === "DELETE" && call.path === "/management/controllers/grace-laptop")).toBe(true);
  });

  it("stops your cloud device from its page", async () => {
    signedInAs("member");
    const calls = serve(
      [device("cloud-1", { name: "Switch cloud", kind: "ec2", type: "cloud", can_edit: false, can_remove: false })],
      [],
      [cloud({ controller_id: "cloud-1" })],
      [],
      { "POST /hosted-machines/m1/lifecycle": [200, { machine: cloud({ controller_id: "cloud-1", desired_state: "stopped" }) }] },
    );
    renderAt("cloud-1");

    expect(await screen.findByRole("heading", { name: "Switch Cloud", level: 2 })).toBeTruthy();
    // Each workspace has its own cloud box: its page says whose.
    expect(screen.getByText(/^This cloud box belongs to .+\. Its files stay in this workspace\.$/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Rename/ })).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "Stop" }));

    expect(await screen.findByText("Stopping your cloud device.")).toBeTruthy();
    expect(calls.find((call) => call.path === "/hosted-machines/m1/lifecycle")?.body).toEqual({ action: "stop", revision: 3 });
  });

  it("says when the device is not one the person can see", async () => {
    signedInAs("member");
    serve([device("laptop")]);
    renderAt("someone-elses");

    await waitFor(() => expect(screen.getByText("This device is no longer one you can see in this workspace.")).toBeTruthy());
  });
});
