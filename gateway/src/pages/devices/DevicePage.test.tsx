import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { signedInAs } from "../../test/signedIn";
import { providersQueryClient } from "../ai-providers/DeviceProviders";
import DevicePage from "./DevicePage";
import type { CloudVersion } from "@switch-console/chat-ui/model/cloud-update";
import { THEIRS, cloud, controller, device, managed, serve } from "./testFixtures";
import type {
  WorkspaceDevice,
  WorkspaceManagedAgent,
} from "@switch-console/switch-client/contracts/management";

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
    // It updates itself: its Controller updates card says it is behind.
    expect(screen.getByText("Controller updates")).toBeTruthy();
    expect(screen.getByText("Behind")).toBeTruthy();
    expect(screen.getByText("Takes logins")).toBeTruthy();
    expect(screen.getByText("Agents · 1")).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Recheck Claude Code on laptop" })).toBeTruthy();
    expect(screen.getByText("100.0 GB free of 500.0 GB")).toBeTruthy();

    fireEvent.click(screen.getByText("helper").closest("button") as HTMLElement);
    expect(await screen.findByText("At /chats/agents/helper")).toBeTruthy();
  });

  it("asks your own device to restart its controller, and says so once the device confirms", async () => {
    signedInAs("member");
    const calls = serve([device("laptop")], [], [], [], {
      "GET /management/operations": [
        [200, [{ id: "op1", state: "pending", result: null }]],
        [200, [{ id: "op1", state: "succeeded", result: { outcome: "succeeded" } }]],
      ],
    });
    renderAt("laptop");

    fireEvent.click(await screen.findByRole("button", { name: /Restart controller/ }));

    // Not before the device answers.
    await waitFor(() =>
      expect(calls.some((call) => call.method === "GET" && call.path === "/management/operations")).toBe(true),
    );
    expect(screen.queryByText(/is restarting/)).toBeNull();
    expect(
      await screen.findByText("laptop is restarting. Its agents come back with it.", undefined, { timeout: 4_000 }),
    ).toBeTruthy();
    const asked = calls.filter((call) => call.method === "POST" && call.path === "/management/operations");
    expect(asked.map((call) => call.body)).toEqual([
      { controller_id: "laptop", agent_id: null, kind: "controller.restart", params: {} },
    ]);
  });

  it("shows the device's own reason when it refuses to restart, not a success", async () => {
    signedInAs("member");
    const reason =
      "This controller runs outside a service, so ending it would only stop it. Restart it on the machine instead.";
    serve([device("laptop")], [], [], [], {
      "GET /management/operations": [
        200,
        [{ id: "op1", state: "failed", result: { outcome: "failed", error: { code: "not_supervised", message: reason } } }],
      ],
    });
    renderAt("laptop");

    fireEvent.click(await screen.findByRole("button", { name: /Restart controller/ }));

    expect(await screen.findByText(reason)).toBeTruthy();
    expect(screen.queryByText(/is restarting/)).toBeNull();
  });

  it("hides Restart only where the device says it runs by hand", async () => {
    signedInAs("member");
    const laptop = device("laptop");
    const withRestart = (can_restart: boolean | null | undefined) =>
      serve([laptop], [], [], [], {
        "GET /management/controllers": [200, [controller(laptop, can_restart === undefined ? {} : { can_restart })]],
      });

    withRestart(false);
    renderAt("laptop");
    expect(await screen.findByRole("button", { name: /Rename/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Restart controller/ })).toBeNull();

    // true: it restarts itself. null: today's and older releases, which list
    // neither restart feature (a browser sign-in alone is no answer). undefined:
    // an older server.
    for (const can_restart of [true, null, undefined]) {
      cleanup();
      providersQueryClient.clear();
      withRestart(can_restart);
      renderAt("laptop");
      expect(await screen.findByRole("button", { name: /Restart controller/ })).toBeTruthy();
    }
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

  it("tells an admin why someone else's device is on another release line, not only in a hover", async () => {
    signedInAs("admin");
    serve([
      {
        ...THEIRS,
        updated_by_console: false,
        version: "0.33.4-dev.997.g84b768d",
        release_withheld: { reason: "different_line", named: "0.33.4", running: "0.33.4-dev.997.g84b768d" },
      },
    ]);
    renderAt("grace-laptop");
    expect(await screen.findByText("Different release line")).toBeTruthy();
    expect(screen.getByText(/runs a development build \(0\.33\.4-dev\.997\.g84b768d\)/)).toBeTruthy();
  });

  it("shows an admin whether someone else's self-updating device is up to date or behind", async () => {
    signedInAs("admin");
    serve([
      {
        ...THEIRS,
        updated_by_console: false,
        version: "0.33.4-dev.998.gd043cf2",
        release: { wanted: "0.33.4-dev.1002.ga99bd0c", running: "0.33.4-dev.998.gd043cf2", current: false, behind: true },
      },
    ]);
    renderAt("grace-laptop");
    expect(await screen.findByText("Controller updates")).toBeTruthy();
    expect(screen.getByText("Behind")).toBeTruthy();
    expect(screen.getByText("Updates itself")).toBeTruthy();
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
    // Each workspace has its own cloud device: its page says whose.
    expect(screen.getByText(/^This cloud device belongs to .+\. Its files stay in this workspace\.$/)).toBeTruthy();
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

function cloudVersion(extra: Partial<CloudVersion> = {}): CloudVersion {
  return {
    current: "0.3.0",
    target: "0.4.0",
    update_available: true,
    can_update: true,
    busy_agents: 0,
    update: null,
    ...extra,
  };
}

/** The person's cloud device, a controller release behind, on a machine with `version` (absent from older servers). */
function serveCloud(version: CloudVersion | undefined, more: Record<string, [number, unknown]> = {}) {
  return serve(
    [
      device("cloud-1", {
        name: "Switch cloud",
        kind: "ec2",
        type: "cloud",
        can_edit: false,
        can_remove: false,
        version: "0.30.0",
        release: { wanted: "0.31.0", running: "0.30.0", current: false },
      }),
    ],
    [],
    [cloud({ controller_id: "cloud-1", ...(version ? { version } : {}) })],
    [],
    more,
  );
}

/** The person's cloud device as a box reports it: updated with the cloud's release, so `updated_by` "console". */
function serveBox(
  providerReports: WorkspaceDevice["provider_reports"],
  agents: WorkspaceManagedAgent[] = [],
) {
  const row = device("cloud-1", {
    name: "Switch cloud",
    kind: "ec2",
    type: "cloud",
    can_edit: false,
    can_remove: false,
    provider_reports: providerReports,
  });
  const own = controller(row);
  own.status!.controller.updated_by = "console";
  return serve([row], agents, [cloud({ controller_id: "cloud-1" })], [], {
    "GET /management/controllers": [200, [own]],
  });
}

const report = (provider: string, auth: string): WorkspaceDevice["provider_reports"][number] => ({
  provider,
  installed: true,
  version: "1.0.0",
  auth,
  auth_source: "local",
  checked_at: "2026-11-12T10:00:00Z",
});

describe("DevicePage: a Switch Cloud box", () => {
  afterEach(() => {
    cleanup();
    providersQueryClient.clear();
    vi.unstubAllGlobals();
  });

  it("says Switch Cloud updates it, not Switch Console", async () => {
    signedInAs("member");
    serveBox([report("claude", "ok")]);
    renderAt("cloud-1");

    const software = (await screen.findByText("Software")).closest("section") as HTMLElement;
    expect(within(software).getByText("Updated with each Switch Cloud release")).toBeTruthy();
    expect(screen.queryByText("Updated with Switch Console")).toBeNull();
  });

  it("warns of no provider merely not signed in, when no agent here runs on it", async () => {
    signedInAs("member");
    serveBox([report("claude", "ok"), report("codex", "missing"), report("pi", "missing")]);
    renderAt("cloud-1");

    expect(await screen.findByText("Software")).toBeTruthy();
    expect(screen.queryByText(/cannot run agents/)).toBeNull();
  });

  it("warns of a provider an agent here runs on that is not signed in, and of an expired sign-in", async () => {
    signedInAs("member");
    serveBox(
      [report("claude", "ok"), report("codex", "missing"), report("pi", "missing"), report("goose", "expired")],
      [managed("coder", { provider: "codex", controller_id: "cloud-1", controller_kind: "ec2" })],
    );
    renderAt("cloud-1");

    expect(await screen.findByText("Some providers cannot run agents")).toBeTruthy();
    const notice = screen.getByText("Some providers cannot run agents").parentElement as HTMLElement;
    expect(notice.textContent).toContain("not signed in");
    expect(notice.textContent).toContain("sign-in expired");
    expect(notice.textContent).not.toMatch(/pi: /i);
  });
});

describe("DevicePage: updating a cloud device", () => {
  afterEach(() => {
    cleanup();
    providersQueryClient.clear();
    vi.unstubAllGlobals();
  });

  it("offers the update in the Switch Cloud card, in place of the controller's Behind", async () => {
    signedInAs("member");
    serveCloud(cloudVersion());
    renderAt("cloud-1");

    expect(await screen.findByText(/^Version: 0\.3\.0/)).toBeTruthy();
    expect(screen.getByTestId("cloud-update").textContent).toContain("Version: 0.3.0 · Update available (0.4.0)");
    expect(screen.getByRole("button", { name: "Update now" })).toBeTruthy();
    // Said once: no notice above the cards and no badge on the Software card's version.
    expect(screen.queryByText("Controller: behind")).toBeNull();
    expect(screen.queryByText("Behind")).toBeNull();
    const software = screen.getByText("Software").closest("section") as HTMLElement;
    expect(within(software).getByText("0.3.0")).toBeTruthy();
  });

  it("updates it now once the person confirms, with no agent busy", async () => {
    signedInAs("member");
    const calls = serveCloud(cloudVersion(), {
      "POST /hosted-machines/m1/update": [
        202,
        {
          version: cloudVersion({
            update: { mode: "now", state: "restarting", started_at: "2026-12-15T10:00:00Z", wait_until: null, error: null },
          }),
          downgraded: false,
        },
      ],
    });
    renderAt("cloud-1");

    fireEvent.click(await screen.findByRole("button", { name: "Update now" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Update your cloud device to 0.4.0?")).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Update now" }));

    await waitFor(() =>
      expect(calls.find((call) => call.path === "/hosted-machines/m1/update")?.body).toEqual({
        mode: "now",
        seen_busy: false,
        target: "0.4.0",
      }),
    );
    expect(await screen.findByText("Restarting, a few minutes")).toBeTruthy();
  });

  it("with agents busy, waits for them when asked to", async () => {
    signedInAs("member");
    const calls = serveCloud(cloudVersion({ busy_agents: 2 }), {
      "POST /hosted-machines/m1/update": [
        202,
        {
          version: cloudVersion({
            update: { mode: "when_idle", state: "waiting", started_at: "2026-12-15T10:00:00Z", wait_until: null, error: null },
          }),
          downgraded: false,
        },
      ],
    });
    renderAt("cloud-1");

    fireEvent.click(await screen.findByRole("button", { name: "Update now" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("2 agents are replying right now.")).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Update when agents finish" }));

    await waitFor(() =>
      expect(calls.find((call) => call.path === "/hosted-machines/m1/update")?.body).toEqual({
        mode: "when_idle",
        seen_busy: true,
        target: "0.4.0",
      }),
    );
    expect(await screen.findByText(/^Waiting for .*to finish replying$/)).toBeTruthy();
  });

  it("with agents busy, focuses the safe choice, and Escape sends nothing", async () => {
    signedInAs("member");
    const calls = serveCloud(cloudVersion({ busy_agents: 2 }));
    renderAt("cloud-1");

    fireEvent.click(await screen.findByRole("button", { name: "Update now" }));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() =>
      expect(document.activeElement).toBe(within(dialog).getByRole("button", { name: "Update when agents finish" })),
    );
    fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(calls.find((call) => call.path === "/hosted-machines/m1/update")).toBeUndefined();
  });

  it.each([
    [403, "not_owner", "Only the person who owns this cloud device can update it."],
    [409, "in_progress", "An update is already in progress."],
    [429, "daily_limit", "You've updated this cloud device 5 times today. Try again tomorrow."],
    [429, "limit", "Too many update requests. Try again in a minute."],
    [429, "busy", "Lots of updates are running. Try again in a few minutes."],
  ])("says a %i %s refusal in a sentence, with no code", async (status, code, text) => {
    signedInAs("member");
    serveCloud(cloudVersion(), {
      "POST /hosted-machines/m1/update": [status, { detail: "Refused for a reason only logs need.", code }],
    });
    renderAt("cloud-1");

    fireEvent.click(await screen.findByRole("button", { name: "Update now" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Update now" }));

    expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.queryByText(/only logs need/)).toBeNull();
  });

  it("shows the steps while it restarts, and holds Stop until it is back", async () => {
    signedInAs("member");
    serveCloud(
      cloudVersion({
        update: { mode: "now", state: "starting", started_at: "2026-12-15T10:00:00Z", wait_until: null, error: null },
      }),
    );
    renderAt("cloud-1");

    expect(await screen.findByText("Starting on 0.4.0")).toBeTruthy();
    expect(screen.getByText("Updating")).toBeTruthy();
    expect((screen.getByRole("button", { name: "Stop" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("says a failed update left it running as it was", async () => {
    signedInAs("member");
    serveCloud(
      cloudVersion({
        update: { mode: "now", state: "failed", started_at: "2026-12-15T10:00:00Z", wait_until: null, error: "start_failed" },
      }),
    );
    renderAt("cloud-1");

    expect(
      await screen.findByText("The update didn't finish. Your cloud device is back on 0.3.0 and your agents are running."),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
    expect(screen.queryByText(/start_failed/)).toBeNull();
  });

  it("from a server that says nothing of versions, shows the card and the Behind badge as before", async () => {
    signedInAs("member");
    serveCloud(undefined);
    renderAt("cloud-1");

    expect(await screen.findByText("Controller: behind")).toBeTruthy();
    expect(screen.getByText("Behind")).toBeTruthy();
    expect(screen.queryByTestId("cloud-update")).toBeNull();
    expect(screen.getByRole("button", { name: "Stop" })).toBeTruthy();
  });

  it("offers no update to someone who may not update it", async () => {
    signedInAs("member");
    serveCloud(cloudVersion({ can_update: false }));
    renderAt("cloud-1");

    expect(await screen.findByText(/^Version: 0\.3\.0/)).toBeTruthy();
    expect(screen.getByTestId("cloud-update").textContent).toContain("Update available (0.4.0)");
    expect(screen.queryByRole("button", { name: "Update now" })).toBeNull();
  });

  /** The Switch Cloud card's version line, and the Software card's Version row. */
  async function versionWords() {
    const line = (await screen.findByTestId("cloud-update")).querySelector("p")?.textContent;
    const software = screen.getByText("Software").closest("section") as HTMLElement;
    const row = within(software).getByText("Version").nextElementSibling?.textContent;
    return { line, row };
  }

  it.each([
    [
      "named, on the newest version",
      { current: "0.4.0", target: null, up_to_date: true, update_available: false, can_update: false },
      "Version: 0.4.0 · Up to date",
      "0.4.0",
      false,
    ],
    ["named, with a newer version out", {}, "Version: 0.3.0 · Update available (0.4.0)", "0.3.0", true],
    [
      "unnamed, on the newest version",
      { current: null, target: null, up_to_date: true, update_available: false, can_update: false },
      "Version: Latest",
      "Latest",
      false,
    ],
    ["unnamed, with a newer version out", { current: null }, "Version: Update available (0.4.0)", "Update available", true],
    ["unnamed, and so is the newer version", { current: null, target: null }, "Version: Update available", "Update available", true],
    ["named, with the newer version unnamed", { target: null }, "Version: 0.3.0 · Update available", "0.3.0", true],
  ] as const)("words the version %s", async (_case, extra, line, row, offered) => {
    signedInAs("member");
    serveCloud(cloudVersion(extra));
    renderAt("cloud-1");

    expect(await versionWords()).toEqual({ line, row });
    expect(screen.getByTestId("cloud-update").textContent).not.toMatch(/older version|Latest.*Up to date|Update available.*Update available/);
    expect(screen.queryByRole("button", { name: "Update now" }) !== null).toBe(offered);
  });

  it("asks to update to a version it has no name for without naming one", async () => {
    signedInAs("member");
    serveCloud(cloudVersion({ current: null, target: null }));
    renderAt("cloud-1");

    fireEvent.click(await screen.findByRole("button", { name: "Update now" }));
    expect(await screen.findByText("Update your cloud device?")).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/older version|Update to /);
  });
});
