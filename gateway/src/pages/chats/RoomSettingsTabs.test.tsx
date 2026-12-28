import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import type { ChatsStore } from "@switch-console/switch-client/stores/chats-store";
import { withChatHost } from "@switch-console/chat-ui/testing";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { type Answer, answerFetch } from "../../test/answerFetch";
import { RoomChat } from "./RoomChat";

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({ user: { id: "me" }, session: { tenant: { id: "t1" } }, canAdminTenant: false }),
}));

// The conversation itself is Console's, tested there.
vi.mock("@switch-console/chat-ui/components/chat-panel", () => ({
  ChatPanel: () => <div data-testid="chat-panel" />,
  useAgentActivities: () => [],
}));

const OWNER = {
  can_write: true,
  can_change_members: true,
  can_invite_agents: true,
  can_add_people: true,
  can_attach: true,
  can_remove_members: true,
  can_manage: true,
  can_archive: true,
  can_manage_admins: true,
  can_unlink: true,
};
const READER = Object.fromEntries(Object.keys(OWNER).map((key) => [key, false]));

function roomJson(overrides: Record<string, unknown> = {}) {
  return {
    id: "r1",
    name: "Bug Triage",
    description: "Where bugs land",
    instructions: "Be brief.",
    agent_ids: ["a1"],
    agent_statuses: { a1: "live" },
    connected_user_names: [],
    bridge_id: "b1",
    bridge_type: "slack",
    bridge_display_name: "Acme Slack",
    channel_type: "public",
    is_console_chat: false,
    archived: false,
    created_at: "2026-01-02T10:00:00Z",
    owner_id: "me",
    owner_name: "Owner Person",
    viewer_is_room_admin: false,
    read_visibility: "public",
    group_id: null,
    group_name: null,
    linked_channel_name: null,
    channel_on_delete: "archived",
    roles: [],
    room_admins: [],
    auto_route: {
      on: false,
      available: true,
      reason: null,
      fallback_agent: null,
      fallback_agent_name: null,
    },
    routing: { mode: "auto_route", agent: null, source: "server_default", fallback_agent: null },
    ...OWNER,
    ...overrides,
  };
}

function chatOf(overrides: Partial<ChatSummary> = {}): ChatSummary {
  return {
    roomId: "r1",
    name: "Bug Triage",
    channelType: "channel_public",
    bridgeType: "slack",
    channelName: null,
    agents: [],
    canManage: true,
    ownsAgent: false,
    memberUserIds: ["me"],
    memberCount: 1,
    unreadCount: 0,
    lastMessage: null,
    ...overrides,
  };
}

function Location() {
  const location = useLocation();
  return <div data-testid="location">{location.pathname + location.search}</div>;
}

const GROUP_CHAT: Partial<ChatSummary> = { bridgeType: null, channelType: "group", agents: [] };

function renderTab(tab: "configuration" | "resources", chat: ChatSummary = chatOf()) {
  const chats = {
    userId: "me",
    chat: (id: string) => (id === chat.roomId ? chat : undefined),
    refreshSummaries: vi.fn(async () => {}),
    dropAgent: vi.fn(),
    leave: vi.fn(async () => {}),
    archived: new Map(),
  } as unknown as ChatsStore;
  render(
    withChatHost(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={[`/chats/rooms/r1?tab=${tab}`]}>
          <RoomChat serverId="web" roomId="r1" />
          <Location />
        </MemoryRouter>
      </QueryClientProvider>,
      { chats },
    ),
  );
  return chats;
}

const QUIET: Record<string, Answer> = {
  "GET /rooms/r1/schedules": [200, []],
  "GET /room-groups": [200, []],
  "GET /rooms": [200, []],
  "GET /agents": [200, [{ id: "a1", name: "triage", display_name: "Triage Assistant" }]],
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("the room's Configuration tab", () => {
  it("shows everything Console's room settings show to the room's owner", async () => {
    answerFetch({ ...QUIET, "GET /rooms/r1": [200, roomJson()] });
    renderTab("configuration");

    expect(await screen.findByRole("heading", { name: "General" })).toBeTruthy();
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Bug Triage");
    expect(screen.getByDisplayValue("Where bugs land")).toBeTruthy();
    expect(screen.getByDisplayValue("Be brief.")).toBeTruthy();
    expect(screen.getByLabelText("Access")).toBeTruthy();
    expect(screen.getByText("Group")).toBeTruthy();
    expect(screen.getByRole("region", { name: "Routing" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Roles" })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Add role/ })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Schedules" })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Add schedule/ })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Room info" })).toBeTruthy();
    expect(screen.getByRole("button", { name: /^Archive$/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Delete room…" })).toBeTruthy();
    expect(
      screen.getByText(/Its slack channel is kept unless you choose to archive it\./),
    ).toBeTruthy();
  });

  it("saves the name, description and instructions in one request and shows what was stored", async () => {
    const calls = answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson()],
      "PATCH /rooms/r1": [200, roomJson({ name: "Triage", instructions: "Be kind." })],
    });
    renderTab("configuration");
    const name = (await screen.findByLabelText("Name")) as HTMLInputElement;
    fireEvent.change(name, { target: { value: "Triage" } });
    fireEvent.change(screen.getByDisplayValue("Be brief."), { target: { value: "Be kind." } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Saved.")).toBeTruthy();
    expect(calls.filter((call) => call.method === "PATCH")).toEqual([
      {
        method: "PATCH",
        path: "/rooms/r1",
        body: { name: "Triage", description: "Where bugs land", instructions: "Be kind." },
      },
    ]);
    expect(name.value).toBe("Triage");
  });

  it("sets the room's routing through the routing route and shows what the server answered", async () => {
    const calls = answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson()],
      "PUT /rooms/r1/routing": [
        200,
        { mode: "mentions_only", agent: null, source: "own", fallback_agent: null },
      ],
    });
    renderTab("configuration");
    fireEvent.click(await screen.findByRole("radio", { name: "Mentions only" }));

    expect(await screen.findByText("Mentions only. This room’s own choice.")).toBeTruthy();
    expect(calls.filter((call) => call.method === "PUT")).toEqual([
      { method: "PUT", path: "/rooms/r1/routing", body: { mode: "mentions_only", agent: null } },
    ]);
  });

  it("shows a room the viewer may not change, without offering changes", async () => {
    answerFetch({ ...QUIET, "GET /rooms/r1": [200, roomJson(READER)] });
    renderTab("configuration", chatOf({ canManage: false }));

    const name = (await screen.findByLabelText("Name")) as HTMLInputElement;
    expect(name.disabled).toBe(true);
    expect(
      screen.getByText(
        "Only Owner Person or a room admin can change this room’s settings.",
      ),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Save" }).parentElement?.className).toContain(
      "hidden",
    );
    expect(screen.queryByRole("button", { name: /Add role/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Add schedule/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Archive$/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete room…" })).toBeNull();
  });

  it("adds a role through the room's roles route", async () => {
    const calls = answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson()],
      "POST /rooms/r1/roles": [
        200,
        [{ name: "reviewer", instructions: "Review it.", exclusive: true, held_by: [] }],
      ],
    });
    renderTab("configuration");
    fireEvent.click(await screen.findByRole("button", { name: /Add role/ }));
    fireEvent.change(screen.getByLabelText("Role name"), { target: { value: "reviewer" } });
    fireEvent.change(screen.getByLabelText("Role instructions"), {
      target: { value: "Review it." },
    });
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getAllByRole("button", { name: "Add role" }).at(-1)!);

    expect(await screen.findByText("reviewer")).toBeTruthy();
    expect(screen.getByText("one at a time")).toBeTruthy();
    expect(calls.find((call) => call.method === "POST")?.body).toEqual({
      name: "reviewer",
      instructions: "Review it.",
      exclusive: true,
    });
  });

  it("deletes the room, keeping its channel unless asked, and goes back to the rooms", async () => {
    const calls = answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson()],
      "DELETE /rooms/r1": [200, { ok: true, channel: null }],
    });
    renderTab("configuration");
    fireEvent.click(await screen.findByRole("button", { name: "Delete room…" }));
    expect(screen.getByText("Also archive the slack channel")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Delete room" }));

    await waitFor(() =>
      expect(screen.getByTestId("location").textContent).toBe("/rooms"),
    );
    const deleted = vi.mocked(fetch).mock.calls.find(([, init]) => init?.method === "DELETE");
    expect(String(deleted?.[0])).toBe("/gateway/rooms/r1?retire_channel=false");
    expect(calls.some((call) => call.method === "DELETE")).toBe(true);
  });

  it("gives a chat made with no messaging app Console's shorter page: general, roles, schedules, room info and leaving", async () => {
    answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson({ bridge_id: null, bridge_type: null, is_console_chat: true })],
    });
    renderTab("configuration", chatOf({ ...GROUP_CHAT, canManage: true }));

    expect(await screen.findByRole("heading", { name: "General" })).toBeTruthy();
    expect(((await screen.findByLabelText("Name")) as HTMLInputElement).disabled).toBe(false);
    expect(screen.getByDisplayValue("Be brief.")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Add role/ })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Room info" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Leave room…" })).toBeTruthy();
    expect(screen.queryByLabelText("Access")).toBeNull();
    expect(screen.queryByText("Group")).toBeNull();
    expect(screen.queryByRole("region", { name: "Routing" })).toBeNull();
    expect(screen.getByRole("heading", { name: "Schedules" })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Add schedule/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Archive$/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete room…" })).toBeNull();
  });

  it("lists a template room's schedules on its shorter page, named after its agents, and pauses one", async () => {
    const schedule = {
      id: "s1",
      room_id: "r1",
      author_id: "me",
      author_agent_id: "a1",
      agent_ids: ["a1"],
      text: "Post the standup.",
      cron: "0 9 * * 1",
      run_at: null,
      timezone: "Europe/London",
      paused: false,
      next_run_at: "2099-01-05T09:00:00Z",
      last_run_at: null,
      last_skipped_at: null,
      last_skip_reason: null,
    };
    const calls = answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson({ bridge_id: null, bridge_type: null, is_console_chat: true })],
      "GET /rooms/r1/schedules": [200, [schedule]],
      "PUT /rooms/r1/schedules/s1/paused": [200, { ...schedule, paused: true }],
    });
    renderTab(
      "configuration",
      chatOf({
        ...GROUP_CHAT,
        canManage: true,
        agents: [
          {
            id: "a1",
            name: "keeper",
            displayName: "Keeper",
            iconUrl: null,
            provider: null,
            alias: null,
            ownerName: null,
            ownedByViewer: true,
          },
        ],
      }),
    );

    expect(await screen.findByText("Post the standup.")).toBeTruthy();
    expect(screen.getByText(/Set up by @Keeper · To @Keeper/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));

    await waitFor(() =>
      expect(calls.find((call) => call.method === "PUT")).toMatchObject({
        path: "/rooms/r1/schedules/s1/paused",
        body: { paused: true },
      }),
    );
  });

  it("renames a chat through the room route", async () => {
    const calls = answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson({ bridge_id: null, bridge_type: null, is_console_chat: true })],
      "PATCH /rooms/r1": [200, roomJson({ bridge_id: null, bridge_type: null, name: "Triage" })],
    });
    renderTab("configuration", chatOf({ ...GROUP_CHAT, canManage: true }));
    fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "Triage" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Saved.")).toBeTruthy();
    expect(calls.find((call) => call.method === "PATCH")?.body).toMatchObject({ name: "Triage" });
  });

  it("offers a chat member who does not manage it only leaving, without reading the room", async () => {
    const calls = answerFetch({ ...QUIET, "GET /rooms/r1": [200, roomJson(READER)] });
    const chats = renderTab("configuration", chatOf({ ...GROUP_CHAT, canManage: false }));

    fireEvent.click(await screen.findByRole("button", { name: "Leave room…" }));
    await waitFor(() => expect(chats.leave).toHaveBeenCalledWith("web", "r1"));
    expect(screen.queryByRole("heading", { name: "General" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Roles" })).toBeNull();
    expect(calls.some((call) => call.path === "/rooms/r1")).toBe(false);
  });
});

describe("the room's Resources tab", () => {
  it("offers attaching and detaching as the room's flags allow", async () => {
    answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson({ can_attach: true, can_unlink: false })],
      "GET /rooms/r1/references": [
        200,
        [
          {
            id: "ref1",
            name: "Repo",
            description: "",
            type: "github",
            value: { urls: ["https://example.com/repo"] },
            read_visibility: "public",
          },
        ],
      ],
      "GET /rooms/r1/documents": [200, []],
      "GET /rooms/r1/packages": [200, []],
      "GET /rooms/r1/linked-rooms": [200, []],
    });
    renderTab("resources");

    expect(await screen.findByText("Repo")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Attach reference/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Attach document/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Attach package/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Detach Repo" })).toBeNull();
    expect(screen.getByRole("button", { name: /Link a room/ })).toBeTruthy();
  });

  it("lets only a chat's managers change its resources, as Console does", async () => {
    const answers: Record<string, Answer> = {
      ...QUIET,
      // The room's own flags would allow it; a chat member who does not manage it still may not.
      "GET /rooms/r1": [200, roomJson({ bridge_id: null, bridge_type: null })],
      "GET /rooms/r1/references": [200, []],
      "GET /rooms/r1/documents": [200, []],
      "GET /rooms/r1/packages": [200, []],
      "GET /rooms/r1/linked-rooms": [200, []],
    };
    answerFetch(answers);
    renderTab("resources", chatOf({ ...GROUP_CHAT, canManage: false }));
    expect(await screen.findByRole("heading", { name: "References" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Attach reference/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Link a room/ })).toBeNull();
    cleanup();

    answerFetch({ ...answers, "GET /rooms/r1": [200, roomJson({ bridge_id: null, bridge_type: null, ...READER })] });
    renderTab("resources", chatOf({ ...GROUP_CHAT, canManage: true }));
    expect(await screen.findByRole("button", { name: /Attach reference/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Link a room/ })).toBeTruthy();
  });

  it("joins wrapped single-newline lines when showing a room document", async () => {
    answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson()],
      "GET /rooms/r1/references": [200, []],
      "GET /rooms/r1/documents": [
        200,
        [
          {
            id: "doc1",
            name: "Runbook",
            description: "Wrapped prose",
            content: "Wrapped line one\nwrapped line two",
            read_visibility: "public",
          },
        ],
      ],
      "GET /rooms/r1/packages": [200, []],
      "GET /rooms/r1/linked-rooms": [200, []],
    });
    renderTab("resources");

    fireEvent.click(await screen.findByText("Runbook"));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => {
      expect(dialog.textContent).toContain("Wrapped line one");
      expect(dialog.textContent).toContain("wrapped line two");
    });
    expect(dialog.querySelector("br")).toBeNull();
  });

  it("shows the room's skills only where the server has skills on rooms, a group chat's too", async () => {
    const answers: Record<string, Answer> = {
      ...QUIET,
      "GET /rooms/r1": [200, roomJson()],
      "GET /rooms/r1/references": [200, []],
      "GET /rooms/r1/documents": [200, []],
      "GET /rooms/r1/packages": [200, []],
      "GET /rooms/r1/linked-rooms": [200, []],
      "GET /rooms/r1/skills": [200, []],
    };
    // An older server's room detail says nothing of skills.
    answerFetch(answers);
    renderTab("resources");
    expect(await screen.findByRole("heading", { name: "References" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Skills" })).toBeNull();
    cleanup();

    answerFetch({ ...answers, "GET /rooms/r1": [200, roomJson({ can_attach_skills: true })] });
    renderTab("resources", chatOf({ ...GROUP_CHAT, canManage: true }));
    expect(await screen.findByRole("heading", { name: "Skills" })).toBeTruthy();
    expect(await screen.findByRole("button", { name: /Attach skill/ })).toBeTruthy();
  });

  it("names a former member's skill as theirs in the attach dialog, never by their old name", async () => {
    answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson({ can_attach_skills: true })],
      "GET /rooms/r1/references": [200, []],
      "GET /rooms/r1/documents": [200, []],
      "GET /rooms/r1/packages": [200, []],
      "GET /rooms/r1/linked-rooms": [200, []],
      "GET /rooms/r1/skills": [200, []],
      "GET /skills": [
        200,
        [
          {
            id: "sk-gone",
            slug: "handover",
            title: "Handover",
            description: "",
            owner_id: "u-gone",
            owner_name: "Mallory",
            owner_in_workspace: false,
            read_visibility: "public",
            file_count: 1,
            created_at: "2026-12-01T00:00:00Z",
            updated_at: "2026-12-01T00:00:00Z",
          },
        ],
      ],
    });
    renderTab("resources");
    fireEvent.click(await screen.findByRole("button", { name: /Attach skill/ }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(await dialog.findByText(/By a former member/)).toBeTruthy();
    expect(dialog.queryByText(/Mallory/)).toBeNull();
    fireEvent.change(dialog.getByRole("textbox"), { target: { value: "mallory" } });
    expect(await dialog.findByText("No skills match “mallory”.")).toBeTruthy();
  });

  it.each([
    "This room has 16 skills, the most it can have; remove one first.",
    "This room already has a skill named 'handover'.",
    "Room 'r1' is archived: it is read-only, and nothing new can be posted in it. Do not retry. Its owner or a room admin can unarchive it.",
  ])("shows the server's own reason when an attach is refused: %s", async (detail) => {
    answerFetch({
      ...QUIET,
      "GET /rooms/r1": [200, roomJson({ can_attach_skills: true })],
      "GET /rooms/r1/references": [200, []],
      "GET /rooms/r1/documents": [200, []],
      "GET /rooms/r1/packages": [200, []],
      "GET /rooms/r1/linked-rooms": [200, []],
      "GET /rooms/r1/skills": [200, []],
      "GET /skills": [
        200,
        [
          {
            id: "sk-1",
            slug: "handover",
            title: "Handover",
            description: "",
            owner_id: "me",
            owner_name: "Me",
            read_visibility: "public",
            file_count: 1,
            created_at: "2026-12-01T00:00:00Z",
            updated_at: "2026-12-01T00:00:00Z",
          },
        ],
      ],
      "POST /rooms/r1/skills/sk-1": [409, { detail }],
    });
    renderTab("resources");
    fireEvent.click(await screen.findByRole("button", { name: /Attach skill/ }));
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.click(await dialog.findByRole("checkbox"));
    fireEvent.click(dialog.getByRole("button", { name: "Attach (1)" }));
    expect(await dialog.findByText(detail)).toBeTruthy();
    cleanup();
  });
});
