import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { userEvent } from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Session } from "@switch-console/switch-client/contracts/workspace";
import type { RoomSummary } from "@switch-console/switch-client/contracts/rooms";
import { useAuth } from "../../data/AuthContext";
import { capabilitiesOf } from "../../data/capabilities";
import { ALL_OFF } from "../../data/featureFlags";
import RoomsPage from "./RoomsPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));
vi.mock("../chats/NewRoomDialog", () => ({
  NewRoomDialog: ({ open, onClose }: { open: boolean; onClose: () => void }) =>
    open ? (
      <div role="dialog" aria-label="New room">
        <button type="button" onClick={onClose}>
          Close dialog
        </button>
      </div>
    ) : null,
}));

function signedIn(role: "admin" | "member" = "admin") {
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
    user: session.user,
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
      ALL_OFF,
    ),
  } as unknown as ReturnType<typeof useAuth>);
}

function room(id: string, extra: Partial<RoomSummary> = {}): RoomSummary {
  return {
    id,
    name: id,
    description: `${id} description`,
    channel_type: null,
    admin_mode: false,
    agent_count: 1,
    connected_user_count: 2,
    connected_user_names: ["Ada", "Grace"],
    bridge_id: null,
    bridge_display_name: null,
    bridge_type: null,
    group_id: null,
    group_name: null,
    owner_id: "u1",
    owner_name: "Ada",
    read_visibility: "private",
    write_visibility: "private",
    created_at: "2026-12-01T10:00:00Z",
    archived: false,
    viewer_is_member: true,
    is_console_chat: true,
    can_write: true,
    can_manage: true,
    can_archive: true,
    can_attach: true,
    can_invite_agents: true,
    can_add_people: true,
    can_remove_members: true,
    can_unlink: true,
    can_transfer: false,
    ...extra,
  };
}

function mockFetch(routes: Record<string, [number, unknown] | (() => [number, unknown])>) {
  const calls: { method: string; path: string }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.pathname + input.search : input.url;
      const path = url.replace(/^https?:\/\/[^/]+/, "").replace(/^\/gateway/, "");
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ method, path });
      const entry = routes[`${method} ${path}`] ?? routes[path];
      if (!entry) return new Response(JSON.stringify([]), { status: 200, headers: { "Content-Type": "application/json" } });
      const [status, body] = typeof entry === "function" ? entry() : entry;
      return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    }),
  );
  return calls;
}

function Where() {
  const { pathname, search } = useLocation();
  return <div data-testid="where">{pathname + search}</div>;
}

function renderRooms(initialEntry: string | { pathname: string; state?: unknown } = "/rooms") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path="/rooms" element={<RoomsPage />} />
        <Route path="/chats/rooms/:roomId" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("RoomsPage", () => {
  it("shows Mine by default, excludes 1-1 direct chats, and reveals others under All rooms", async () => {
    signedIn();
    mockFetch({
      "GET /rooms?include_archived=true": [
        200,
        [
          room("r-mine", { name: "Alpha", is_console_chat: true }),
          room("r-direct", { name: "Buddy DM", is_console_chat: true, channel_type: "direct" }),
          room("r-other", {
            name: "ops",
            owner_id: "u2",
            owner_name: "Grace",
            viewer_is_member: false,
            is_console_chat: false,
            bridge_id: "b1",
            bridge_type: "slack",
            bridge_display_name: "Acme Slack",
            read_visibility: "public",
          }),
        ],
      ],
    });

    renderRooms();

    await waitFor(() => expect(screen.getByRole("button", { name: "Open Alpha" })).toBeTruthy());
    expect(screen.queryByRole("button", { name: "Open Buddy DM" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Open ops" })).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "All rooms" }));
    expect(screen.getByRole("button", { name: "Open ops" })).toBeTruthy();
    expect(screen.getByText("#ops")).toBeTruthy();
    expect(screen.getByText("Yours")).toBeTruthy();
  });

  it("writes a channel on an app as #name, and a direct conversation on one by its name", async () => {
    signedIn();
    mockFetch({
      "GET /rooms?include_archived=true": [
        200,
        [
          room("r-channel", {
            name: "sandbox",
            is_console_chat: false,
            bridge_id: "b1",
            bridge_type: "zulip",
            bridge_display_name: "Zulip",
          }),
          room("r-dm", {
            name: "Ada / notes-helper",
            channel_type: "direct",
            is_console_chat: false,
            bridge_id: "b1",
            bridge_type: "zulip",
            bridge_display_name: "Zulip",
          }),
        ],
      ],
    });

    renderRooms();

    await waitFor(() => expect(screen.getByText("#sandbox")).toBeTruthy());
    expect(screen.getByText("Ada / notes-helper")).toBeTruthy();
    expect(screen.queryByText("#Ada / notes-helper")).toBeNull();
  });

  it("navigates to /chats/rooms/:roomId when clicking a room card", async () => {
    signedIn();
    mockFetch({
      "GET /rooms?include_archived=true": [200, [room("room-1", { name: "Design" })]],
    });

    renderRooms();

    const openBtn = await screen.findByRole("button", { name: "Open Design" });
    await userEvent.click(openBtn);
    expect(screen.getByTestId("where").textContent).toBe("/chats/rooms/room-1");
  });

  it("filters by search and switches between Active and Archived", async () => {
    signedIn();
    mockFetch({
      "GET /rooms?include_archived=true": [
        200,
        [
          room("r1", { name: "Incident response" }),
          room("r2", { name: "Release notes" }),
          room("r3", { name: "Old project", archived: true }),
        ],
      ],
    });

    renderRooms();

    await screen.findByRole("button", { name: "Open Incident response" });
    expect(screen.getByRole("button", { name: "Open Release notes" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Open Old project" })).toBeNull();

    await userEvent.type(screen.getByRole("textbox", { name: "Search rooms by name" }), "release");
    expect(screen.queryByRole("button", { name: "Open Incident response" })).toBeNull();
    expect(screen.getByRole("button", { name: "Open Release notes" })).toBeTruthy();

    await userEvent.clear(screen.getByRole("textbox", { name: "Search rooms by name" }));
    await userEvent.click(screen.getByRole("button", { name: "Archived" }));
    expect(screen.getByRole("button", { name: "Open Old project" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Open Release notes" })).toBeNull();
  });

  it("opens NewRoomDialog from Create room button and ?new=room", async () => {
    signedIn();
    mockFetch({ "GET /rooms?include_archived=true": [200, []] });

    renderRooms("/rooms?new=room");

    expect(await screen.findByRole("dialog", { name: "New room" })).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Close dialog" }));
    expect(screen.queryByRole("dialog", { name: "New room" })).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Create room" }));
    expect(screen.getByRole("dialog", { name: "New room" })).toBeTruthy();
  });

  it("confirms and archives a room, and hides the actions menu when not allowed", async () => {
    signedIn();
    let archived = false;
    const calls = mockFetch({
      "GET /rooms?include_archived=true": () => [
        200,
        [
          room("r-manage", { name: "Editable", is_console_chat: false, archived }),
          room("r-ro", { name: "ReadOnly", can_archive: false, can_manage: false }),
        ],
      ],
      "POST /rooms/r-manage/archive": () => {
        archived = true;
        return [200, room("r-manage", { name: "Editable", is_console_chat: false, archived: true })];
      },
    });

    renderRooms();

    await screen.findByRole("button", { name: "Open Editable" });
    expect(screen.queryByRole("button", { name: "ReadOnly actions" })).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Editable actions" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Archive" }));

    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: "Archive" }));

    await waitFor(() =>
      expect(calls).toContainEqual({ method: "POST", path: "/rooms/r-manage/archive" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Open Editable" })).toBeNull(),
    );
  });

  it("shows a one-shot navigation notice and allows dismissing it", async () => {
    signedIn();
    mockFetch({ "GET /rooms?include_archived=true": [200, []] });

    renderRooms({ pathname: "/rooms", state: { notice: "Room deleted." } });

    expect(await screen.findByText("Room deleted.")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText("Room deleted.")).toBeNull();
  });
});
