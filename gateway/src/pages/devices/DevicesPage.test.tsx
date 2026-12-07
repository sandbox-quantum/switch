import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ALL_OFF } from "../../data/featureFlags";
import { answer, signedInAs } from "../../test/signedIn";
import { providersQueryClient } from "../ai-providers/DeviceProviders";
import DevicesPage from "./DevicesPage";
import { THEIRS, cloud, controller, device, managed, serve } from "./testFixtures";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));
vi.mock("../../components/DataTable", () => import("../../test/FakeDataTable"));

/** The items of a row's "…" menu: each label, with its reason when it is unavailable. */
async function menuOf(rowId: string, name: string): Promise<string[]> {
  fireEvent.click(within(await screen.findByTestId(`row-${rowId}`)).getByRole("button", { name: `Actions for ${name}` }));
  return within(await screen.findByRole("menu"))
    .getAllByRole("menuitem")
    .map((item) => item.textContent ?? "");
}

function Where() {
  const location = useLocation();
  return <p>At {location.pathname}</p>;
}

function renderAt(path = "/settings/devices") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/settings/devices" element={<DevicesPage />} />
        <Route path="/settings/devices/:deviceId" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

/** A device's card, by the name on it. */
async function card(name: string): Promise<HTMLElement> {
  const label = await screen.findByText(name, { selector: "div" });
  return label.closest('[role="button"]') as HTMLElement;
}

describe("DevicesPage", () => {
  afterEach(() => {
    cleanup();
    providersQueryClient.clear();
    vi.unstubAllGlobals();
  });

  it("shows an admin everyone's devices as Switch Console's cards, each with its owner, opening its page", async () => {
    signedInAs("admin");
    serve([device("laptop"), THEIRS], [managed("helper")]);
    renderAt();

    expect(await screen.findByText("Devices that host agents in Acme, yours and everyone else's.")).toBeTruthy();
    expect(within(await card("grace-laptop")).getByText("Grace · No agents")).toBeTruthy();
    expect(within(await card("laptop")).getByText("Ada · 1 agent")).toBeTruthy();
    fireEvent.click(await card("grace-laptop"));
    expect(await screen.findByText("At /settings/devices/grace-laptop")).toBeTruthy();
  });

  it("shows a member their own devices, without owners, and the removed ones folded away", async () => {
    signedInAs("member");
    serve([device("laptop")], [], [], [controller(device("old-box"), { state: "revoked", revoked_at: "2026-11-01T10:00:00Z" })]);
    renderAt();

    expect(await screen.findByText("Devices that host your agents in Acme.")).toBeTruthy();
    expect(within(await card("laptop")).getByText("No agents")).toBeTruthy();
    expect(screen.queryByText("old-box")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Removed/ }));
    expect(await card("old-box")).toBeTruthy();
  });

  it("removes someone else's device from its card, saying whose it is", async () => {
    signedInAs("admin");
    const calls = serve([THEIRS]);
    renderAt();

    fireEvent.click(within(await card("grace-laptop")).getByRole("button", { name: "grace-laptop actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: /Remove/ }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/Grace's device grace-laptop stops running agents/)).toBeTruthy();
    expect(within(dialog).getByText(/The agent on it stops, and runs again once it's put on another device/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));

    expect(await screen.findByText("Removed grace-laptop.")).toBeTruthy();
    expect(calls.some((call) => call.method === "DELETE" && call.path === "/management/controllers/grace-laptop")).toBe(true);
  });

  it("renames your own device from its card", async () => {
    signedInAs("member");
    serve([device("laptop")]);
    renderAt();

    fireEvent.click(within(await card("laptop")).getByRole("button", { name: "laptop actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: /Rename/ }));
    expect(await screen.findByRole("dialog")).toBeTruthy();
    expect(screen.getByDisplayValue("laptop")).toBeTruthy();
  });

  it("shows your cloud device while Switch sets it up, and filters by it where Switch Cloud is offered", async () => {
    signedInAs("member", { ...ALL_OFF, hosted_agents: true });
    serve([device("laptop")], [], [cloud({ state: "provisioning" })]);
    renderAt();

    expect(await card("Switch Cloud")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Switch Cloud" }));
    await waitFor(() => expect(screen.queryByText("laptop", { selector: "div" })).toBeNull());
    expect(await card("Switch Cloud")).toBeTruthy();
  });

  it("shows your sleeping cloud device and its agent asleep, muted, and an offline computer as offline", async () => {
    signedInAs("member", { ...ALL_OFF, hosted_agents: true });
    const offline = {
      state: "offline" as const,
      connection: {
        connected_at: "2026-11-12T09:00:00Z",
        disconnected_at: "2026-11-12T09:30:00Z",
        disconnect_reason: "socket_closed",
      },
    };
    serve(
      [device("cloud-1", { ...offline, kind: "ec2", type: "cloud", can_edit: false, can_remove: false }), device("laptop", offline)],
      [managed("scout", { controller_id: "cloud-1", controller_kind: "ec2", controller_state: "offline", process: null })],
      [
        cloud({
          controller_id: "cloud-1",
          state: "stopped",
          desired_state: "stopped",
          stop_reason: "idle",
          sleeping: true,
          backend: "box",
          agents: ["scout"],
        }),
      ],
    );
    renderAt();

    const sleeping = await card("Switch Cloud");
    expect(await within(sleeping).findByLabelText("Asleep")).toBeTruthy();
    expect(within(sleeping).getByLabelText("Asleep").className).toContain("bg-foreground-muted");
    expect(within(await card("laptop")).getByLabelText("Offline").className).toContain("bg-red-500");
    expect(within(await screen.findByTestId("row-scout")).getByText("asleep")).toBeTruthy();
  });

  it("shows an admin another person's sleeping cloud device and its agent asleep, muted", async () => {
    signedInAs("admin", { ...ALL_OFF, hosted_agents: true });
    serve(
      [
        device("grace-cloud", {
          kind: "ec2",
          type: "cloud",
          state: "offline",
          owner_id: "u2",
          owner_name: "Grace",
          can_edit: false,
          can_recheck: false,
          can_remove: false,
          cloud_rest: {
            state: "stopped",
            desired_state: "stopped",
            sleeping: true,
            stopped_by_admin: false,
            error_code: null,
            retain_until: null,
            backend: "box",
            start: null,
          },
        }),
      ],
      [
        managed("ranger", {
          controller_id: "grace-cloud",
          controller_kind: "ec2",
          controller_state: "offline",
          owner_id: "u2",
          owner_name: "Grace",
          process: null,
        }),
      ],
    );
    renderAt();

    const sleeping = await card("Switch Cloud");
    expect(await within(sleeping).findByLabelText("Asleep")).toBeTruthy();
    expect(within(sleeping).getByLabelText("Asleep").className).toContain("bg-foreground-muted");
    expect(within(await screen.findByTestId("row-ranger")).getByText("asleep")).toBeTruthy();
  });

  it("offers no Switch Cloud filter where Switch Cloud is not offered", async () => {
    signedInAs("member");
    serve([device("laptop")]);
    renderAt();

    expect(await card("laptop")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Switch Cloud" })).toBeNull();
    expect(screen.getByRole("button", { name: "Computers" })).toBeTruthy();
  });

  it("opens the device's page from a link to the old details", async () => {
    signedInAs("member");
    serve([device("laptop")]);
    renderAt("/settings/devices?device=laptop");

    expect(await screen.findByText("At /settings/devices/laptop")).toBeTruthy();
  });

  it("opens Add device", async () => {
    signedInAs("member");
    serve([device("laptop")], [], [], [], { "POST /management/enrollment-codes": [201, { code: "ABCD-1234", expires_at: "2026-11-12T11:00:00Z", server_url: null }] });
    renderAt();

    fireEvent.click(await screen.findByRole("button", { name: "Add device" }));
    expect(await screen.findByRole("dialog")).toBeTruthy();
  });

  it("disables what an agent on an offline device can't do, with the reason", async () => {
    signedInAs("member");
    serve([device("laptop", { state: "offline" })], [managed("helper", { controller_state: "offline" })]);
    renderAt();

    // Pausing is kept for when the device is back; restarting is only for now.
    expect(await menuOf("helper", "helper")).toEqual([
      "Pause",
      "Restartlaptop is offline.",
      "Edit",
      "Stop managing",
      "Delete",
    ]);
  });

  it("pauses an agent on an offline device, saying when it takes effect", async () => {
    signedInAs("member");
    const calls = answer({
      "GET /management/workspace": [
        200,
        {
          devices: [device("laptop", { state: "offline" })],
          managed_agents: [managed("helper", { controller_state: "offline" })],
          operations: [],
        },
      ],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
      "GET /management/providers": [200, { providers: [] }],
      "PATCH /management/agents/helper": [200, {}],
    });
    renderAt();

    await menuOf("helper", "helper");
    fireEvent.click(screen.getByRole("menuitem", { name: /Pause/ }));

    expect(await screen.findByText("Pausing helper. laptop does it once it's back.")).toBeTruthy();
    expect(calls.find((call) => call.method === "PATCH")?.body).toEqual({ desired_state: "stopped" });
  });

  it("lets an admin stop managing or delete someone else's agent, and nothing more", async () => {
    signedInAs("admin");
    const calls = serve(
      [THEIRS],
      [managed("theirs", { owner_id: "u2", owner_name: "Grace", controller_id: "grace-laptop", controller_name: "grace-laptop", can_edit: false })],
    );
    renderAt();

    expect(await menuOf("theirs", "theirs")).toEqual(["Stop managing", "Delete"]);
    fireEvent.click(screen.getByRole("menuitem", { name: /Delete/ }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/Delete theirs\? It stops running on grace-laptop/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    expect(await screen.findByText("Deleted theirs.")).toBeTruthy();
    expect(calls.some((call) => call.method === "DELETE" && call.path === "/agents/theirs")).toBe(true);
  });

  it("says when the devices can't be loaded", async () => {
    signedInAs("member");
    answer({
      "GET /management/workspace": [500, { error: { code: "internal", message: "boom", retryable: true } }],
      "GET /hosted-machines": [200, { available: false, machines: [] }],
      "GET /management/providers": [200, { providers: [] }],
    });
    renderAt();

    // The list is read once more before it is given up on.
    await waitFor(() => expect(screen.getByText(/Couldn.t load the devices: boom/)).toBeTruthy(), { timeout: 3000 });
  });
});
