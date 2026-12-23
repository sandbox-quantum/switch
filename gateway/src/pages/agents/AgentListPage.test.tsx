import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render as renderUi, screen, waitFor, within } from "@testing-library/react";
import { userEvent } from "@testing-library/user-event";
import type { ReactElement, ReactNode } from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Session } from "@switch-console/switch-client/contracts/workspace";
import type { AgentListEntry } from "@switch-console/switch-client/contracts/agents";
import { useAuth } from "../../data/AuthContext";
import { capabilitiesOf } from "../../data/capabilities";
import { ALL_OFF, type FeatureFlags } from "../../data/featureFlags";
import { clickOutsideDialog } from "../../test/clickOutsideDialog";
import { expectedBuddyName } from "@switch-console/chat-ui/model/buddy";
import { providersQueryClient } from "../ai-providers/DeviceProviders";
import AgentListPage, { deviceLabels, pendingBuddyMatches } from "./AgentListPage";
import { servedProvider } from "../../test/servedProviders";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

/** Ada, signed in to Acme, as an admin of it or a member. */
function signedInAs(role: "admin" | "member", features: FeatureFlags = ALL_OFF) {
  const tenant = {
    id: "t1",
    slug: "acme",
    name: "Acme",
    role,
    organization_role: null,
    organization_id: null,
  };
  const session: Session = {
    user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
    tenant,
    tenants: [tenant],
    state: "ready",
    can_create_workspace: false,
    can_add_workspace: false,
    invite_email_enabled: false,
    can_manage_connector_apps: false,
  } as unknown as Session;
  vi.mocked(useAuth).mockReturnValue({
    session,
    capabilities: capabilitiesOf(
      session,
      {
        id: "t1",
        slug: "acme",
        name: "Acme",
        role,
        administers: role === "admin",
        can_delete: false,
        can_manage_data_protection: false,
        members_from_directory: false,
      },
      features,
    ),
  } as unknown as ReturnType<typeof useAuth>);
}

function agent(id: string, ownerId: string, extra: Partial<AgentListEntry> = {}): AgentListEntry {
  return {
    id,
    name: id,
    display_name: null,
    description: `${id} does things`,
    connector_type: "Claude Code",
    connection_model: "auto_session",
    tool_count: 3,
    model_count: 1,
    owner_id: ownerId,
    owner_name: ownerId === "u1" ? "Ada" : "Grace",
    oauth_client_id: null,
    created_at: "2026-11-01T10:00:00+00:00",
    parent_agent_id: null,
    known_agent_type: null,
    known_agent_options: null,
    can_manage: true,
    can_rename: true,
    can_edit_options: false,
    can_transfer: true,
    can_delete: true,
    transfer_blocked_reason: null,
    suspension: null,
    status: "online",
    device: null,
    ...extra,
  };
}

/** Renders under a react-query client of its own, as `WebChatHost` gives every page. */
function render(ui: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return renderUi(ui, {
    wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
}

type Route = [number, unknown];

function answer(routes: Record<string, Route | Route[]>) {
  const calls: { method: string; path: string }[] = [];
  const queues = new Map(Object.entries(routes).map(([key, value]) => [key, Array.isArray(value[0]) ? [...(value as Route[])] : [value as Route]]));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      const path = String(input).replace(/^\/gateway/, "").split("?")[0];
      calls.push({ method, path });
      const queue = queues.get(`${method} ${path}`);
      const [status, body] = (queue && (queue.length > 1 ? queue.shift() : queue[0])) ?? [404, { detail: `unmocked ${method} ${path}` }];
      return new Response(JSON.stringify(body), { status });
    }),
  );
  return calls;
}

/** Scout, Ada's agent on her Switch Cloud device. */
const scout = (status: "online" | "offline") =>
  agent("scout", "u1", {
    status,
    device: { id: "cloud-1", name: "Switch Cloud", owner_name: "Ada", removed: false },
  });

/** Ada's cloud machines: the one scout runs on. */
const machine = (extra: Record<string, unknown>) => ({
  available: true,
  machines: [
    {
      machine_id: "m1",
      stop_reason: null,
      stopped_by_admin: false,
      revision: 2,
      instance_type: null,
      error: null,
      error_code: null,
      retain_until: null,
      heartbeat_at: null,
      disk: null,
      memory: null,
      agents: ["scout"],
      controller_id: "cloud-1",
      backend: "box",
      start: null,
      ...extra,
    },
  ],
});

/** The cloud machines read while the device sleeps, then ready on every read after. */
const ASLEEP_THEN_READY: Route[] = [
  [200, machine({ state: "stopped", desired_state: "stopped", sleeping: true })],
  [200, machine({ state: "ready", desired_state: "running", sleeping: false })],
];

/** The agents on screen, by the name each card's button reads; a dialog open over them hides them from the accessibility tree, not from the page. */
const cards = () =>
  screen.queryAllByRole("button", { name: /^Open /, hidden: true }).map((button) => button.getAttribute("aria-label")!.slice(5));

/** Picks `option` from the filter labelled `label`. */
async function pick(label: string, option: string) {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("combobox", { name: label }));
  await user.click(await screen.findByRole("option", { name: option }));
}

/** Opens a card's actions menu. */
async function openActions(name: string) {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: `${name} actions` }));
  return screen.findByRole("menu");
}

const show = () =>
  render(
    <MemoryRouter>
      <AgentListPage />
    </MemoryRouter>,
  );

describe("AgentListPage", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    providersQueryClient.clear();
  });

  it("starts an admin on their own agents, hiding another person's switch-buddy", async () => {
    signedInAs("admin");
    answer({ "GET /agents": [200, [agent("mine", "u1"), agent("switch-buddy-grace", "u2")]] });
    show();

    await waitFor(() => expect(cards()).toEqual(["mine"]));
    expect(screen.getByText("Agents in Acme.")).toBeTruthy();
    const owner = screen.getByRole("combobox", { name: "Owner" });
    expect(within(owner).getByText("My agents")).toBeTruthy();
    expect(screen.queryByText("Showing your agents. Choose All owners to see everyone's.")).toBeNull();

    // My agents leads, and the viewer is not offered again by name.
    await userEvent.setup().click(owner);
    const options = within(await screen.findByRole("listbox")).getAllByRole("option").map((o) => o.textContent);
    expect(options).toEqual(["My agents", "All owners", "Grace"]);
  });

  it("shows an admin every agent in the workspace once they choose All owners", async () => {
    signedInAs("admin");
    answer({ "GET /agents": [200, [agent("mine", "u1"), agent("switch-buddy-grace", "u2")]] });
    show();

    await waitFor(() => expect(cards()).toEqual(["mine"]));
    await pick("Owner", "All owners");
    await waitFor(() => expect(cards()).toEqual(["mine", "switch-buddy-grace"]));
    // Whose each one is, for an admin who sees everyone's.
    expect(screen.getByText("by Grace")).toBeTruthy();
    expect(screen.getAllByText("Online")).toHaveLength(2);
  });

  it("tells an admin who owns no agents that others' are one choice away", async () => {
    signedInAs("admin");
    answer({ "GET /agents": [200, [agent("theirs", "u2")]] });
    show();

    const hint = await screen.findByText("Showing your agents. Choose All owners to see everyone's.");
    expect(cards()).toEqual([]);
    expect(screen.getByRole("button", { name: "Add agent" })).toBeTruthy();
    expect(screen.queryByText("No agent here matches these filters.")).toBeNull();

    await pick("Owner", "All owners");
    await waitFor(() => expect(cards()).toEqual(["theirs"]));
    expect(hint.isConnected).toBe(false);
  });

  it("gives an admin in an empty workspace only the add tile, with no hint", async () => {
    signedInAs("admin");
    answer({ "GET /agents": [200, []] });
    show();

    await waitFor(() => expect(screen.getAllByRole("button", { name: "Add agent" })).toHaveLength(1));
    expect(screen.queryByText(/Showing your agents/)).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Owner" })).toBeNull();
  });

  it("shows a member only their own agents, and says so", async () => {
    signedInAs("member");
    answer({ "GET /agents": [200, [agent("mine", "u1"), agent("theirs", "u2")]] });
    show();

    await waitFor(() => expect(cards()).toEqual(["mine"]));
    expect(screen.getByText("The agents you own in Acme.")).toBeTruthy();
    // One owner to pick from is no filter at all.
    expect(screen.queryByRole("combobox", { name: "Owner" })).toBeNull();
    expect(screen.queryByText(/^by /)).toBeNull();
  });

  it("opens an agent from its card", async () => {
    signedInAs("admin");
    answer({ "GET /agents": [200, [agent("mine", "u1")]] });
    render(
      <MemoryRouter initialEntries={["/agents"]}>
        <Routes>
          <Route path="/agents" element={<AgentListPage />} />
          <Route path="/chats/agents/:id" element={<p>chat page</p>} />
        </Routes>
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "Open mine" }));
    expect(await screen.findByText("chat page")).toBeTruthy();
  });

  it("leaves only the add tile in an empty workspace, and it opens Add agent", async () => {
    signedInAs("member");
    answer({ "GET /agents": [200, []] });
    show();

    await waitFor(() => expect(screen.getAllByRole("button", { name: "Add agent" })).toHaveLength(1));
    const add = screen.getByRole("button", { name: "Add agent" });
    expect(cards()).toEqual([]);
    // The tile says what to do; no sentence says the list is empty.
    expect(screen.queryByText(/No agents in Acme/)).toBeNull();
    // Nothing to filter or search.
    expect(screen.queryByRole("combobox", { name: "Type" })).toBeNull();
    expect(screen.queryByLabelText("Search agents")).toBeNull();
    fireEvent.click(add);
    expect(await screen.findByRole("dialog")).toBeTruthy();
  });

  it("words a search that matches none of a member's agents for them", async () => {
    signedInAs("member");
    answer({ "GET /agents": [200, [agent("mine", "u1")]] });
    show();

    fireEvent.change(await screen.findByLabelText("Search agents"), { target: { value: "nothing like it" } });
    expect(await screen.findByText("None of your agents match these filters.")).toBeTruthy();
    expect(cards()).toEqual([]);
  });

  it("offers only the statuses some agent has", async () => {
    signedInAs("admin");
    answer({ "GET /agents": [200, [agent("a", "u1", { status: "offline" }), agent("b", "u1", { status: "not_tracked" })]] });
    show();

    await userEvent.setup().click(await screen.findByRole("combobox", { name: "Status" }));
    const options = within(await screen.findByRole("listbox")).getAllByRole("option").map((o) => o.textContent);
    expect(options).toEqual(["All statuses", "Offline", "Not tracked"]);
  });

  it("says an agent on your sleeping cloud device is asleep, muted, and filters it so", async () => {
    signedInAs("member", { ...ALL_OFF, agent_management: true, hosted_agents: true });
    answer({
      "GET /agents": [
        200,
        [
          agent("scout", "u1", {
            status: "offline",
            device: { id: "cloud-1", name: "Switch Cloud", owner_name: "Ada", removed: false },
          }),
          agent("helper", "u1", {
            status: "offline",
            device: { id: "laptop", name: "Laptop", owner_name: "Ada", removed: false },
          }),
        ],
      ],
      "GET /hosted-machines": [
        200,
        {
          available: true,
          machines: [
            {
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
              controller_id: "cloud-1",
              backend: "box",
              start: null,
            },
          ],
        },
      ],
    });
    show();

    const asleep = await screen.findByText("Asleep");
    expect(asleep.getAttribute("title")).toBe("Asleep: wakes on the next message");
    expect(asleep.querySelector("span")?.className).toContain("bg-foreground-muted");
    // Only the agent on the laptop, which is really offline, says so.
    expect(screen.getAllByText("Offline")).toHaveLength(1);

    await pick("Status", "Asleep");
    await waitFor(() => expect(cards()).toEqual(["scout"]));
  });

  it("reads the list again when your sleeping cloud device is back, so its agent stops reading Offline", async () => {
    signedInAs("member", { ...ALL_OFF, agent_management: true, hosted_agents: true });
    const calls = answer({
      // The list is read while the device sleeps, then once it is back.
      "GET /agents": [
        [200, [scout("offline")]],
        [200, [scout("online")]],
      ],
      "GET /hosted-machines": ASLEEP_THEN_READY,
    });
    show();
    await screen.findByText("Asleep");
    expect(calls.filter((call) => call.path === "/agents")).toHaveLength(1);

    // The device wakes: the next read of the cloud machines says it is ready.
    await providersQueryClient.invalidateQueries({ queryKey: ["cloud-rests"] });

    await screen.findByText("Online");
    expect(screen.queryByText("Offline")).toBeNull();
    expect(calls.filter((call) => call.path === "/agents")).toHaveLength(2);
  });

  describe("while an agent is due back from a woken cloud device", () => {
    beforeEach(() => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      signedInAs("member", { ...ALL_OFF, agent_management: true, hosted_agents: true });
    });

    afterEach(() => {
      vi.useRealTimers();
    });

    /** Opens the page on a sleeping device, wakes it, and waits for the read of the list that follows at once. */
    async function wake(lists: Route[]) {
      const calls = answer({ "GET /agents": lists, "GET /hosted-machines": ASLEEP_THEN_READY });
      const reads = () => calls.filter((call) => call.path === "/agents").length;
      const page = show();
      await screen.findByText("Asleep");
      await providersQueryClient.invalidateQueries({ queryKey: ["cloud-rests"] });
      await waitFor(() => expect(reads()).toBe(2));
      return { reads, page };
    }

    const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

    it("reads the list every 5 seconds until the agent is online, then stops", async () => {
      const { reads } = await wake([
        [200, [scout("offline")]],
        // Its device is back, but the agent has not connected yet.
        [200, [scout("offline")]],
        [200, [scout("online")]],
      ]);
      await screen.findByText("Offline");

      await pass(4_000);
      expect(reads()).toBe(2);
      await pass(1_000);
      expect(reads()).toBe(3);
      await screen.findByText("Online");

      await pass(120_000);
      expect(reads()).toBe(3);
    });

    it("stops reading after a minute for an agent that never comes online", async () => {
      const { reads } = await wake([[200, [scout("offline")]]]);

      // The read on waking, then one every 5 seconds.
      await pass(55_000);
      expect(reads()).toBe(2 + 11);

      await pass(10_000);
      const atTheDeadline = reads();
      await pass(120_000);
      expect(reads()).toBe(atTheDeadline);
      expect(screen.getByText("Offline")).toBeTruthy();
    });

    it("stops reading when the page is left", async () => {
      const { reads, page } = await wake([[200, [scout("offline")]]]);

      page.unmount();
      await pass(120_000);
      expect(reads()).toBe(2);
    });
  });

  it("says what a missing owner means, and names a sub-agent's parent", async () => {
    signedInAs("admin");
    answer({
      "GET /agents": [
        200,
        [
          agent("orphan", "u1", { owner_id: null, owner_name: null, created_at: "2026-11-03T10:00:00+00:00" }),
          agent("nameless", "u9", { owner_name: null, created_at: "2026-11-02T10:00:00+00:00" }),
          agent("child", "u1", { parent_agent_id: "orphan" }),
        ],
      ],
    });
    show();

    await pick("Owner", "All owners");
    // The Owner list, once opened, keeps its own "No owner" option in the page.
    await waitFor(() =>
      expect(screen.getAllByText("No owner").filter((el) => el.closest("[role=option]") === null)).toHaveLength(1),
    );
    expect(screen.getByText("by an unknown owner")).toBeTruthy();
    expect(screen.getByText("under orphan · by Ada")).toBeTruthy();
  });

  it("says why the list could not load, rather than show an empty one", async () => {
    signedInAs("admin");
    answer({ "GET /agents": [503, { detail: "The database is unavailable." }] });
    show();

    expect(await screen.findByText(/Couldn't load the agents: The database is unavailable/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Add agent" })).toBeNull();
  });

  it("offers a blocked transfer greyed, with the server's reason, and no delete where it may not", async () => {
    signedInAs("admin");
    answer({
      "GET /agents": [
        200,
        [
          agent("managed", "u2", {
            can_manage: false,
            can_rename: false,
            can_transfer: false,
            can_delete: false,
            transfer_blocked_reason: "This agent is managed on its owner's device and can't be transferred.",
          }),
        ],
      ],
    });
    show();

    await pick("Owner", "All owners");
    const menu = await openActions("managed");
    const transfer = within(menu).getByRole("menuitem", { name: /Transfer ownership/ });
    expect(transfer.getAttribute("aria-disabled")).toBe("true");
    expect(within(transfer).getByText(/can't be transferred/)).toBeTruthy();
    expect(within(menu).queryByRole("menuitem", { name: /Delete/ })).toBeNull();
    expect(within(menu).queryByRole("menuitem", { name: /Rename/ })).toBeNull();
  });

  it("has no actions menu on an agent the viewer may do nothing to", async () => {
    signedInAs("admin");
    answer({
      "GET /agents": [
        200,
        [agent("locked", "u2", { can_manage: false, can_rename: false, can_transfer: false, can_delete: false })],
      ],
    });
    show();

    await pick("Owner", "All owners");
    await waitFor(() => expect(cards()).toEqual(["locked"]));
    expect(screen.queryByRole("button", { name: "locked actions" })).toBeNull();
  });

  it("offers delete alone to a workspace or org admin who may not otherwise manage the agent", async () => {
    signedInAs("admin");
    answer({
      "GET /agents": [
        200,
        [agent("theirs", "u2", { can_manage: false, can_rename: false, can_transfer: false, can_delete: true })],
      ],
    });
    show();

    await pick("Owner", "All owners");
    const menu = await openActions("theirs");
    expect(within(menu).getByRole("menuitem", { name: /Delete/ })).toBeTruthy();
    expect(within(menu).queryByRole("menuitem", { name: /Rename/ })).toBeNull();
    expect(within(menu).queryByRole("menuitem", { name: /Transfer ownership/ })).toBeNull();
  });

  it("hides delete where the server refuses it, even where the agent may otherwise be managed", async () => {
    signedInAs("admin");
    answer({
      "GET /agents": [200, [agent("mine", "u1", { can_manage: true, can_delete: false })]],
    });
    show();

    const menu = await openActions("mine");
    expect(within(menu).queryByRole("menuitem", { name: /Delete/ })).toBeNull();
  });

  it("keeps the delete dialog open with the server's reason when the delete is refused", async () => {
    signedInAs("admin");
    answer({
      "GET /agents": [200, [agent("parent", "u1"), agent("child", "u1", { parent_agent_id: "parent" })]],
      "DELETE /agents/parent": [403, { detail: "Only the agent's owner or an admin can delete it." }],
    });
    show();

    fireEvent.click(within(await openActions("parent")).getByRole("menuitem", { name: /Delete/ }));
    const dialog = await screen.findByRole("dialog", { name: "Delete agent" });
    expect(within(dialog).getByText(/Its sub-agent stays, as a top-level agent/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    expect(await within(dialog).findByText("Only the agent's owner or an admin can delete it.")).toBeTruthy();
    expect(screen.getByRole("dialog", { name: "Delete agent" })).toBeTruthy();
  });

  it("refreshes the list when a delete is refused because the agent is already gone", async () => {
    signedInAs("admin");
    const calls = answer({
      "GET /agents": [
        [200, [agent("gone", "u1"), agent("kept", "u1")]],
        [200, [agent("kept", "u1")]],
      ],
      "DELETE /agents/gone": [404, { detail: "Agent not found: gone" }],
    });
    show();

    fireEvent.click(within(await openActions("gone")).getByRole("menuitem", { name: /Delete/ }));
    const dialog = await screen.findByRole("dialog", { name: "Delete agent" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    expect(await within(dialog).findByText("Agent not found: gone")).toBeTruthy();
    await waitFor(() => expect(cards()).toEqual(["kept"]));
    expect(calls.filter((call) => call.method === "GET" && call.path === "/agents")).toHaveLength(2);
  });

  it("keeps the delete dialog's words while it closes, though the list changes under it", async () => {
    signedInAs("admin");
    answer({
      "GET /agents": [
        [200, [agent("parent", "u1"), agent("child", "u1", { parent_agent_id: "parent" })]],
        // After the delete, the child has no parent, as the server answers.
        [200, [agent("child", "u1")]],
      ],
      "DELETE /agents/parent": [200, { ok: true, bridge_cleanup_failures: [] }],
    });
    show();

    fireEvent.click(within(await openActions("parent")).getByRole("menuitem", { name: /Delete/ }));
    const dialog = await screen.findByRole("dialog", { name: "Delete agent" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await screen.findByText('Deleted "parent".');
    await waitFor(() => expect(cards()).toEqual(["child"]));

    // Still on screen as it fades out, with what it said when it opened.
    expect(dialog.textContent).toContain('Delete "parent"?');
    expect(dialog.textContent).toContain("Its sub-agent stays, as a top-level agent.");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Delete agent" })).toBeNull());
  });

  it("deletes, refreshes the list, and says so", async () => {
    signedInAs("admin");
    const calls = answer({
      "GET /agents": [
        [200, [agent("doomed", "u1"), agent("kept", "u1")]],
        [200, [agent("kept", "u1")]],
      ],
      "DELETE /agents/doomed": [200, { ok: true, bridge_cleanup_failures: [] }],
    });
    show();

    fireEvent.click(within(await openActions("doomed")).getByRole("menuitem", { name: /Delete/ }));
    const dialog = await screen.findByRole("dialog", { name: "Delete agent" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    // A plain success is a snackbar, not a notice on the page.
    const said = await screen.findByText('Deleted "doomed".');
    expect(said.closest(".MuiSnackbar-root")).not.toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    await waitFor(() => expect(cards()).toEqual(["kept"]));
    expect(calls.filter((call) => call.method === "GET" && call.path === "/agents")).toHaveLength(2);
  });

  it("keeps the last list under a warning when a refresh fails", async () => {
    signedInAs("admin");
    answer({
      "GET /agents": [
        [200, [agent("doomed", "u1"), agent("kept", "u1")]],
        [503, { detail: "The database is unavailable." }],
      ],
      "DELETE /agents/doomed": [200, { ok: true, bridge_cleanup_failures: [] }],
    });
    show();

    fireEvent.click(within(await openActions("doomed")).getByRole("menuitem", { name: /Delete/ }));
    const dialog = await screen.findByRole("dialog", { name: "Delete agent" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    expect(await screen.findByText(/Couldn't refresh the agents: The database is unavailable/)).toBeTruthy();
    expect(cards()).toEqual(["doomed", "kept"]);
  });

  it("shows devices only where agent management is on", async () => {
    signedInAs("admin");
    answer({
      "GET /agents": [200, [agent("managed", "u1", { device: { id: "d1", name: "Laptop", owner_name: "Ada", removed: false } })]],
    });
    show();
    await waitFor(() => expect(cards()).toEqual(["managed"]));
    expect(screen.queryByRole("combobox", { name: "Device" })).toBeNull();
    expect(screen.queryByText("Claude Code · Laptop")).toBeNull();
    cleanup();

    signedInAs("admin", { ...ALL_OFF, agent_management: true });
    show();
    expect(await screen.findByRole("combobox", { name: "Device" })).toBeTruthy();
    expect(screen.getByText("Claude Code · Laptop")).toBeTruthy();
  });

  it("tells apart devices that share a name by their owner, and marks a removed one", () => {
    const labels = deviceLabels([
      agent("a", "u1", { device: { id: "d1", name: "Switch Cloud", owner_name: "Ada", removed: false } }),
      // Placed on Grace's device, though Ada owns the agent: the device says whose it is.
      agent("b", "u1", { device: { id: "d2", name: "Switch Cloud", owner_name: "Grace", removed: false } }),
      agent("c", "u1", { device: { id: "d3", name: "Old laptop", owner_name: "Ada", removed: true } }),
    ]);

    expect(labels.get("d1")).toBe("Switch Cloud · Ada");
    expect(labels.get("d2")).toBe("Switch Cloud · Grace");
    expect(labels.get("d3")).toBe("Old laptop (removed)");
  });

  it("filters to top-level agents from the Parent filter", async () => {
    signedInAs("admin");
    answer({
      "GET /agents": [200, [agent("parent", "u1"), agent("child", "u1", { parent_agent_id: "parent" })]],
    });
    show();

    await waitFor(() => expect(cards()).toHaveLength(2));
    await pick("Parent", "Top level");
    await waitFor(() => expect(cards()).toEqual(["parent"]));
  });

  describe("New agent, where Switch runs agents on people's devices", () => {
    const managed = { ...ALL_OFF, agent_management: true };
    const cloudDevice = {
      id: "box",
      name: "Switch cloud",
      description: null,
      kind: "ec2",
      platform: { os: "linux", arch: "x64", os_version: "6" },
      state: "online",
      public_key: { alg: "X25519", key: "k", key_id: "k1" },
      workspaces_dir: "/home/agents/workspaces",
      status: {
        providers: [
          { provider: "claude", installed: true, auth: "ok", version: "2", auth_source: "sealed", checked_at: "2026-11-25T08:00:00Z" },
          { provider: "codex", installed: true, auth: "missing", version: "1", auth_source: null, checked_at: "2026-11-25T08:00:00Z" },
        ],
      },
    };
    const providers = {
      providers: [
        servedProvider("claude", "Claude"),
        servedProvider("codex", "Codex"),
      ],
    };

    afterEach(() => providersQueryClient.clear());

    it("opens Console's dialog from the add tile, creates the agent on the person's device, and opens it", async () => {
      signedInAs("member", managed);
      const calls = answer({
        "GET /hosted-machines": [200, { available: false, machines: [] }],
        "GET /agents": [200, []],
        "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: true }],
        "GET /management/controllers": [200, [cloudDevice]],
        "GET /management/providers": [200, providers],
        "POST /management/agents": [201, { agent_id: "a9", name: "helper" }],
        "PUT /agents/a9/addressing-policy": [200, {}],
      });
      render(
        <MemoryRouter initialEntries={["/agents"]}>
          <Routes>
            <Route path="/agents" element={<AgentListPage />} />
            <Route path="/chats/agents/:id" element={<p>agent page</p>} />
          </Routes>
        </MemoryRouter>,
      );

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByText("New agent")).toBeTruthy();
      expect(within(dialog).getByRole("button", { name: "Change the agent's icon" })).toBeTruthy();
      expect(within(dialog).getByRole("button", { name: "Start from a template" })).toBeTruthy();
      expect(await within(dialog).findByText("Runs as a managed agent on Switch Cloud.")).toBeTruthy();
      expect(within(dialog).getByText("Run location")).toBeTruthy();
      // Codex is installed there but not signed in: its card offers to sign in on the device.
      expect(within(dialog).getByRole("button", { name: "Sign in with Codex on Switch Cloud" })).toBeTruthy();
      await waitFor(() =>
        expect(within(dialog).getByRole("button", { name: /^Claude/ }).getAttribute("aria-pressed")).toBe("true"),
      );

      fireEvent.change(within(dialog).getByPlaceholderText("Name this agent"), { target: { value: "helper" } });
      fireEvent.change(within(dialog).getByPlaceholderText("What is this agent for?"), { target: { value: "Helps" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Add agent" }));

      expect(await screen.findByText("agent page")).toBeTruthy();
      const post = vi.mocked(fetch).mock.calls.find(([, init]) => init?.method === "POST");
      expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({
        name: "helper",
        description: "Helps",
        controller_id: "box",
        desired_state: "running",
        definition: { provider: "claude", directory: "/home/agents/workspaces/helper", isolation: "isolated" },
      });
      expect(calls).toContainEqual({ method: "PUT", path: "/agents/a9/addressing-policy" });
    });

    it("runs the agent on the person's Switch Cloud device, claiming it, with no Run location", async () => {
      signedInAs("member", managed);
      const machine = {
        machine_id: "m1",
        state: "provisioning",
        desired_state: "running",
        stopped_by_admin: false,
        sleeping: false,
        revision: 1,
        controller_id: "box",
      };
      const calls = answer({
        "GET /hosted-machines": [200, { available: true, machines: [] }],
        "POST /hosted-machines/ensure": [200, machine],
        "GET /agents": [200, []],
        "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: true }],
        "GET /management/controllers": [200, [cloudDevice]],
        "GET /management/providers": [200, providers],
        "POST /management/agents": [201, { agent_id: "a9", name: "helper" }],
        "PUT /agents/a9/addressing-policy": [200, {}],
      });
      render(
        <MemoryRouter initialEntries={["/agents"]}>
          <Routes>
            <Route path="/agents" element={<AgentListPage />} />
            <Route path="/chats/agents/:id" element={<p>agent page</p>} />
          </Routes>
        </MemoryRouter>,
      );

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      const dialog = await screen.findByRole("dialog");
      expect(await within(dialog).findByText("Runs on your Switch Cloud device.")).toBeTruthy();
      expect(within(dialog).queryByText("Run location")).toBeNull();
      expect(calls).toContainEqual({ method: "POST", path: "/hosted-machines/ensure" });
      await waitFor(() =>
        expect(within(dialog).getByRole("button", { name: /^Claude/ }).getAttribute("aria-pressed")).toBe("true"),
      );

      fireEvent.change(within(dialog).getByPlaceholderText("Name this agent"), { target: { value: "helper" } });
      fireEvent.change(within(dialog).getByPlaceholderText("What is this agent for?"), { target: { value: "Helps" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Add agent" }));

      expect(await screen.findByText("agent page")).toBeTruthy();
      const post = vi.mocked(fetch).mock.calls.find(([input, init]) => init?.method === "POST" && String(input).endsWith("/management/agents"));
      expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({ controller_id: "box", definition: { isolation: "isolated" } });
    });

    it("offers Switch Cloud or the person's own devices once they have added one, Switch Cloud first", async () => {
      signedInAs("member", managed);
      const machine = {
        machine_id: "m1",
        state: "running",
        desired_state: "running",
        stopped_by_admin: false,
        sleeping: false,
        revision: 1,
        controller_id: "box",
      };
      answer({
        "GET /hosted-machines": [200, { available: true, machines: [machine] }],
        "GET /agents": [200, []],
        "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: true }],
        "GET /management/controllers": [200, [{ ...cloudDevice, id: "laptop", kind: "daemon", name: "Laptop" }, cloudDevice]],
        "GET /management/providers": [200, providers],
      });
      show();

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      const dialog = await screen.findByRole("dialog");
      expect(await within(dialog).findByText("Run location")).toBeTruthy();
      expect(within(dialog).queryByText("Runs on your Switch Cloud device.")).toBeNull();
      expect(await within(dialog).findByText("Runs as a managed agent on Switch Cloud.")).toBeTruthy();
    });

    it.each([
      ["a Switch Cloud device", "ec2", true],
      ["the person's own device", "daemon", false],
    ])("starts a new Pi agent on %s with bypass %s", async (_where, kind, bypass) => {
      signedInAs("member", { ...managed, additional_agent_providers: true });
      const device = {
        ...cloudDevice,
        kind,
        status: {
          providers: [
            { provider: "pi", installed: true, auth: "ok", version: "1.8.0", auth_source: "sealed", checked_at: "2026-11-25T08:00:00Z" },
          ],
        },
      };
      answer({
        "GET /hosted-machines": [200, { available: false, machines: [] }],
        "GET /agents": [200, []],
        "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: true }],
        "GET /management/controllers": [200, [device]],
        "GET /management/providers": [200, { providers: [servedProvider("pi", "Pi")] }],
        "POST /management/agents": [201, { agent_id: "a9", name: "helper" }],
        "PUT /agents/a9/addressing-policy": [200, {}],
      });
      render(
        <MemoryRouter initialEntries={["/agents"]}>
          <Routes>
            <Route path="/agents" element={<AgentListPage />} />
            <Route path="/chats/agents/:id" element={<p>agent page</p>} />
          </Routes>
        </MemoryRouter>,
      );

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      const dialog = await screen.findByRole("dialog");
      await waitFor(() =>
        expect(within(dialog).getByRole("button", { name: /^Pi/ }).getAttribute("aria-pressed")).toBe("true"),
      );
      fireEvent.change(within(dialog).getByPlaceholderText("Name this agent"), { target: { value: "helper" } });
      fireEvent.change(within(dialog).getByPlaceholderText("What is this agent for?"), { target: { value: "Helps" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Add agent" }));

      expect(await screen.findByText("agent page")).toBeTruthy();
      const post = vi.mocked(fetch).mock.calls.find(([input, init]) => init?.method === "POST" && String(input).endsWith("/management/agents"));
      expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({
        definition: { provider: "pi", auto_mode: false, auto_approve: bypass },
      });
    });

    it("says which of Switch Cloud's model logins a provider uses, asks which where several fit, and stores it", async () => {
      signedInAs("member", { ...managed, additional_agent_providers: true });
      const goose = servedProvider("goose", "Goose");
      answer({
        "GET /hosted-machines": [200, { available: false, machines: [] }],
        "GET /agents": [200, []],
        "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: true }],
        "GET /management/controllers": [
          200,
          [
            {
              ...cloudDevice,
              model_logins: true,
              status: {
                providers: [
                  ...cloudDevice.status.providers,
                  {
                    provider: "goose",
                    installed: true,
                    auth: "ok",
                    version: "1",
                    auth_source: "sealed",
                    checked_at: "2026-11-25T08:00:00Z",
                    box_model_login: "anthropic",
                  },
                ],
              },
            },
          ],
        ],
        "GET /management/controllers/box/provider-logins": [
          200,
          [
            { provider: "model:anthropic", revision: 1, key_id: "k1", updated_at: "2026-12-01T10:00:00Z" },
            { provider: "model:amazon-bedrock", revision: 1, key_id: "k1", updated_at: "2026-12-01T10:00:00Z" },
          ],
        ],
        "GET /management/providers": [
          200,
          {
            providers: [
              ...providers.providers,
              { ...goose, cloud: { ...goose.cloud!, model_providers: ["anthropic", "amazon-bedrock"] } },
            ],
          },
        ],
        "POST /management/agents": [201, { agent_id: "a9", name: "helper" }],
        "PUT /agents/a9/addressing-policy": [200, {}],
      });
      render(
        <MemoryRouter initialEntries={["/agents"]}>
          <Routes>
            <Route path="/agents" element={<AgentListPage />} />
            <Route path="/chats/agents/:id" element={<p>agent page</p>} />
          </Routes>
        </MemoryRouter>,
      );

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      const dialog = await screen.findByRole("dialog");
      const card = await within(dialog).findByRole("button", { name: /^Goose/ });
      await waitFor(() => expect(within(card).getByText("Uses the box's Anthropic login")).toBeTruthy());
      fireEvent.click(card);
      const picker = within(dialog).getByRole("combobox", { name: "Model login" });
      await userEvent.click(picker);
      await userEvent.click(await screen.findByRole("option", { name: "Amazon Bedrock" }));
      await waitFor(() => expect(within(card).getByText("Uses the box's Amazon Bedrock login")).toBeTruthy());

      fireEvent.change(within(dialog).getByPlaceholderText("Name this agent"), { target: { value: "helper" } });
      fireEvent.change(within(dialog).getByPlaceholderText("What is this agent for?"), { target: { value: "Helps" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Add agent" }));

      expect(await screen.findByText("agent page")).toBeTruthy();
      const post = vi.mocked(fetch).mock.calls.find(([input, init]) => init?.method === "POST" && String(input).endsWith("/management/agents"));
      expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({
        definition: { provider: "goose", advanced_config: { modelLogin: "amazon-bedrock" } },
      });
    });

    it("says the model login Switch Cloud reported a provider runs on, past a refused first one", async () => {
      signedInAs("member", { ...managed, additional_agent_providers: true });
      const goose = servedProvider("goose", "Goose");
      answer({
        "GET /hosted-machines": [200, { available: false, machines: [] }],
        "GET /agents": [200, []],
        "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: true }],
        "GET /management/controllers": [
          200,
          [
            {
              ...cloudDevice,
              model_logins: true,
              status: {
                providers: [
                  ...cloudDevice.status.providers,
                  {
                    provider: "goose",
                    installed: true,
                    auth: "ok",
                    version: "1",
                    auth_source: "sealed",
                    checked_at: "2026-11-25T08:00:00Z",
                    box_model_login: "amazon-bedrock",
                  },
                ],
              },
            },
          ],
        ],
        "GET /management/controllers/box/provider-logins": [
          200,
          [
            { provider: "model:anthropic", revision: 1, key_id: "k1", updated_at: "2026-12-01T10:00:00Z" },
            { provider: "model:amazon-bedrock", revision: 1, key_id: "k1", updated_at: "2026-12-01T10:00:00Z" },
          ],
        ],
        "GET /management/providers": [
          200,
          {
            providers: [
              ...providers.providers,
              { ...goose, cloud: { ...goose.cloud!, model_providers: ["anthropic", "amazon-bedrock"] } },
            ],
          },
        ],
        "POST /management/agents": [201, { agent_id: "a9", name: "helper" }],
        "PUT /agents/a9/addressing-policy": [200, {}],
      });
      render(
        <MemoryRouter initialEntries={["/agents"]}>
          <Routes>
            <Route path="/agents" element={<AgentListPage />} />
            <Route path="/chats/agents/:id" element={<p>agent page</p>} />
          </Routes>
        </MemoryRouter>,
      );

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      const dialog = await screen.findByRole("dialog");
      const card = await within(dialog).findByRole("button", { name: /^Goose/ });
      // The box refused its Anthropic login and runs Goose on Bedrock.
      await waitFor(() => expect(within(card).getByText("Uses the box's Amazon Bedrock login")).toBeTruthy());
      expect(within(card).queryByText(/Anthropic/)).toBeNull();
      fireEvent.click(card);
      expect(within(dialog).getByRole("combobox", { name: "Model login" }).textContent).toContain("Amazon Bedrock");

      fireEvent.change(within(dialog).getByPlaceholderText("Name this agent"), { target: { value: "helper" } });
      fireEvent.change(within(dialog).getByPlaceholderText("What is this agent for?"), { target: { value: "Helps" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Add agent" }));

      expect(await screen.findByText("agent page")).toBeTruthy();
      const post = vi.mocked(fetch).mock.calls.find(([input, init]) => init?.method === "POST" && String(input).endsWith("/management/agents"));
      expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({
        definition: { provider: "goose", advanced_config: { modelLogin: "amazon-bedrock" } },
      });
    });

    it("says nothing of model logins without the experimental providers", async () => {
      signedInAs("member", managed);
      const goose = servedProvider("goose", "Goose");
      answer({
        "GET /hosted-machines": [200, { available: false, machines: [] }],
        "GET /agents": [200, []],
        "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: true }],
        "GET /management/controllers": [200, [{ ...cloudDevice, model_logins: true }]],
        "GET /management/controllers/box/provider-logins": [
          200,
          [{ provider: "model:anthropic", revision: 1, key_id: "k1", updated_at: "2026-12-01T10:00:00Z" }],
        ],
        "GET /management/providers": [
          200,
          { providers: [...providers.providers, { ...goose, cloud: { ...goose.cloud!, model_providers: ["anthropic"] } }] },
        ],
      });
      show();

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      const dialog = await screen.findByRole("dialog");
      await waitFor(() =>
        expect(within(dialog).getByRole("button", { name: /^Claude/ }).getAttribute("aria-pressed")).toBe("true"),
      );
      expect(within(dialog).queryByText(/Uses the box's/)).toBeNull();
      expect(vi.mocked(fetch).mock.calls.some(([input]) => String(input).includes("provider-logins"))).toBe(false);
    });

    it("closes on a click outside it, but not while the agent is being made", async () => {
      signedInAs("member", managed);
      answer({
        "GET /hosted-machines": [200, { available: false, machines: [] }],
        "GET /agents": [200, []],
        "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: true }],
        "GET /management/controllers": [200, [cloudDevice]],
        "GET /management/providers": [200, providers],
      });
      const answered = vi.mocked(fetch).getMockImplementation()!;
      vi.mocked(fetch).mockImplementation((input, init) =>
        init?.method === "POST" ? new Promise<Response>(() => {}) : answered(input, init),
      );
      show();

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      await screen.findByRole("dialog");
      clickOutsideDialog();
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      const dialog = await screen.findByRole("dialog");
      await waitFor(() =>
        expect(within(dialog).getByRole("button", { name: /^Claude/ }).getAttribute("aria-pressed")).toBe("true"),
      );
      fireEvent.change(within(dialog).getByPlaceholderText("Name this agent"), { target: { value: "helper" } });
      fireEvent.change(within(dialog).getByPlaceholderText("What is this agent for?"), { target: { value: "Helps" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Add agent" }));
      await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
      clickOutsideDialog();
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(screen.getByRole("dialog")).toBe(dialog);
    });

    it("offers even an admin no link to add an agent that runs elsewhere", async () => {
      signedInAs("admin", managed);
      answer({
        "GET /agents": [200, []],
        "GET /agents/known-types": [200, []],
        "GET /management/controllers": [200, []],
        "GET /management/providers": [200, providers],
      });
      show();

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      const dialog = await screen.findByRole("dialog");
      expect(await within(dialog).findByRole("button", { name: "Start from a template" })).toBeTruthy();
      expect(within(dialog).queryByRole("button", { name: "Add an agent that runs elsewhere" })).toBeNull();
    });

    it("opens Add device from the CLI, under where a Switch Cloud agent runs", async () => {
      signedInAs("member", managed);
      const machine = {
        machine_id: "m1",
        state: "running",
        desired_state: "running",
        stopped_by_admin: false,
        sleeping: false,
        revision: 1,
        controller_id: "box",
      };
      const calls = answer({
        "GET /hosted-machines": [200, { available: true, machines: [machine] }],
        "GET /agents": [200, []],
        "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: true }],
        "GET /management/controllers": [200, [cloudDevice]],
        "GET /management/providers": [200, providers],
        "POST /management/enrollment-codes": [201, { code: "ABCD-1234", expires_at: "2026-11-12T11:00:00Z", server_url: null }],
      });
      show();

      fireEvent.click(await screen.findByRole("button", { name: "Add agent" }));
      const dialog = await screen.findByRole("dialog");
      expect(await within(dialog).findByText("Runs on your Switch Cloud device.")).toBeTruthy();
      expect(within(dialog).getByRole("link", { name: "Switch Console" })).toBeTruthy();
      fireEvent.click(within(dialog).getByRole("button", { name: "the CLI" }));
      // New agent closes, and Add device opens in its place, on its naming
      // step; the code comes with the command, on the next.
      await waitFor(() => expect(screen.queryByText("New agent")).toBeNull());
      expect(await screen.findByRole("heading", { name: /^Add a device/ })).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
      expect(await screen.findByText("ABCD-1234")).toBeTruthy();
      expect(calls).toContainEqual({ method: "POST", path: "/management/enrollment-codes" });
    });
  });
  describe("switch-buddy before it exists", () => {
    /** Switch Cloud: buddy setup is offered. */
    const offered: FeatureFlags = { ...ALL_OFF, hosted_agents: true, agent_management: true };
    const name = expectedBuddyName({ name: "Ada", email: "ada@example.com" });
    const machine = { controller_id: "box" };
    const device = (providers: { provider: string; auth: string }[]) => ({
      id: "box",
      name: "Switch Cloud",
      state: "online",
      status: { providers: providers.map((each) => ({ ...each, installed: true })) },
    });
    const providers = { providers: [servedProvider("claude", "Claude Code")] };

    /** Ada's list, her own managed agents, and what her Switch Cloud device reports. */
    function serve({
      agents = [agent("mine", "u1")],
      managed = [],
      signedIn = true,
    }: {
      agents?: AgentListEntry[];
      managed?: unknown[];
      signedIn?: boolean;
    } = {}) {
      return answer({
        "GET /agents": [200, agents],
        "GET /management/agents": [200, managed],
        "GET /hosted-machines": [200, { available: true, machines: [machine] }],
        "GET /management/controllers": [200, [device(signedIn ? [{ provider: "claude", auth: "ok" }] : [])]],
        "GET /management/providers": [200, providers],
      });
    }

    function Where() {
      const location = useLocation();
      return <p>at {location.pathname + location.search}</p>;
    }

    const showRoutes = () =>
      render(
        <MemoryRouter initialEntries={["/agents"]}>
          <Routes>
            <Route path="/agents" element={<AgentListPage />} />
            <Route path="/get-started" element={<Where />} />
          </Routes>
        </MemoryRouter>,
      );

    const pendingCard = () => screen.queryByRole("group", { name });

    it("leads the grid after the add tile, and starts with the provider already signed in", async () => {
      signedInAs("member", offered);
      serve();
      showRoutes();

      const card = await screen.findByRole("group", { name });
      expect(within(card).getByText(name)).toBeTruthy();
      expect(within(card).getByText("Not set up yet")).toBeTruthy();
      const start = await within(card).findByRole("button", { name: "Start with Claude Code" });
      // Right after the add tile, before the agents.
      const add = screen.getByRole("button", { name: "Add agent" });
      expect(add.nextElementSibling).toBe(card);
      // Not an agent yet: nothing to open, no actions menu, not among the agents.
      expect(within(card).queryByRole("button", { name: /^Open / })).toBeNull();
      expect(within(card).queryByRole("button", { name: /actions$/ })).toBeNull();
      await waitFor(() => expect(cards()).toEqual(["mine"]));

      fireEvent.click(start);
      expect(await screen.findByText("at /get-started?from=pending&start=claude")).toBeTruthy();
    });

    it("sends to Get started to choose a provider when none is signed in", async () => {
      signedInAs("member", offered);
      serve({ signedIn: false });
      showRoutes();

      const card = await screen.findByRole("group", { name });
      await waitFor(() => expect(within(card).queryByRole("button", { name: /^Start with/ })).toBeNull());
      fireEvent.click(await within(card).findByRole("button", { name: "Set up" }));
      expect(await screen.findByText("at /get-started?from=pending")).toBeTruthy();
    });

    it("shows it beside the only add tile when the person has no agents yet", async () => {
      signedInAs("member", offered);
      serve({ agents: [] });
      showRoutes();

      expect(await screen.findByRole("group", { name })).toBeTruthy();
      expect(cards()).toEqual([]);
      expect(screen.queryByLabelText("Search agents")).toBeNull();
    });

    it("is gone once the person has a buddy", async () => {
      signedInAs("member", offered);
      const calls = serve({ agents: [agent("mine", "u1")], managed: [{ agent_id: "b1", name, template: null }] });
      showRoutes();

      await waitFor(() => expect(cards()).toEqual(["mine"]));
      await waitFor(() => expect(calls).toContainEqual({ method: "GET", path: "/management/agents" }));
      // Settled: the managed agents are read, and still no card.
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(pendingCard()).toBeNull();
    });

    it("is never offered where Switch does not offer buddy setup", async () => {
      signedInAs("member", ALL_OFF);
      const calls = serve();
      showRoutes();

      await waitFor(() => expect(cards()).toEqual(["mine"]));
      expect(pendingCard()).toBeNull();
      expect(calls).not.toContainEqual({ method: "GET", path: "/management/agents" });
    });

    it("shows no card while the person's agents could not be read", async () => {
      signedInAs("member", offered);
      answer({
        "GET /agents": [200, [agent("mine", "u1")]],
        "GET /management/agents": [500, { error: { code: "boom", message: "No.", retryable: false } }],
      });
      showRoutes();

      await waitFor(() => expect(cards()).toEqual(["mine"]));
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(pendingCard()).toBeNull();
    });

    it("shows an admin, viewing everyone's agents, only their own pending buddy, marked as theirs", async () => {
      signedInAs("admin", offered);
      serve({ agents: [agent("mine", "u1"), agent("theirs", "u2")] });
      showRoutes();

      const card = await screen.findByRole("group", { name });
      expect(within(card).getByText("by Ada")).toBeTruthy();
      await pick("Owner", "All owners");
      await waitFor(() => expect(cards()).toEqual(["mine", "theirs"]));
      expect(screen.getAllByRole("group")).toHaveLength(1);
    });

    it("keeps to the search and filters, and is never counted as a match", async () => {
      signedInAs("admin", offered);
      serve({ agents: [agent("mine", "u1"), agent("theirs", "u2")] });
      showRoutes();
      await screen.findByRole("group", { name });
      await pick("Owner", "All owners");
      const search = screen.getByLabelText("Search agents");

      // A search for its name keeps it; the sentence speaks only of agents.
      fireEvent.change(search, { target: { value: "buddy" } });
      expect(pendingCard()).toBeTruthy();
      expect(cards()).toEqual([]);
      expect(screen.getByText("No agent here matches these filters.")).toBeTruthy();
      // A search for something else hides it.
      fireEvent.change(search, { target: { value: "theirs" } });
      expect(pendingCard()).toBeNull();
      expect(cards()).toEqual(["theirs"]);
      fireEvent.change(search, { target: { value: "" } });
      expect(pendingCard()).toBeTruthy();

      // It has no status yet, so any status filter hides it.
      await pick("Status", "Online");
      expect(pendingCard()).toBeNull();
      await pick("Status", "All statuses");
      expect(pendingCard()).toBeTruthy();

      // Another owner hides it; the viewer keeps it.
      await pick("Owner", "Grace");
      expect(pendingCard()).toBeNull();
      await pick("Owner", "My agents");
      expect(pendingCard()).toBeTruthy();

      // It will be a top-level agent.
      await pick("Parent", "Top level");
      expect(pendingCard()).toBeTruthy();
    });
  });

  describe("pendingBuddyMatches", () => {
    const base = { needle: "", name: "switch-buddy-ada", userId: "u1", userName: "Ada" };

    it("keeps the card with no filter or search", () => {
      expect(pendingBuddyMatches({ ...base, filters: { type: "all", status: "all", parent: "all" } })).toBe(true);
    });

    it("hides it for any type, status or device filter", () => {
      expect(pendingBuddyMatches({ ...base, filters: { type: "Claude Code" } })).toBe(false);
      expect(pendingBuddyMatches({ ...base, filters: { status: "online" } })).toBe(false);
      expect(pendingBuddyMatches({ ...base, filters: { device: "box" } })).toBe(false);
    });

    it("keeps it at Top level and the viewer as owner only", () => {
      expect(pendingBuddyMatches({ ...base, filters: { parent: "top-level" } })).toBe(true);
      expect(pendingBuddyMatches({ ...base, filters: { parent: "a1" } })).toBe(false);
      expect(pendingBuddyMatches({ ...base, filters: { owner: "u1" } })).toBe(true);
      expect(pendingBuddyMatches({ ...base, filters: { owner: "u2" } })).toBe(false);
    });

    it("matches a search on its name or the viewer's", () => {
      expect(pendingBuddyMatches({ ...base, filters: {}, needle: "buddy" })).toBe(true);
      expect(pendingBuddyMatches({ ...base, filters: {}, needle: "ada" })).toBe(true);
      expect(pendingBuddyMatches({ ...base, filters: {}, needle: "helper" })).toBe(false);
    });
  });
});
