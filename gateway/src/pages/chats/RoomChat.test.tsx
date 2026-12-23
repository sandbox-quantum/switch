import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import type { ChatsStore } from "@switch-console/switch-client/stores/chats-store";
import { withChatHost } from "@switch-console/chat-ui/testing";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RoomChat } from "./RoomChat";

function LocationDisplay() {
  const location = useLocation();
  return <div data-testid="location">{location.pathname + location.search}</div>;
}

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "me" },
    session: { tenant: { id: "t1", name: "Acme" } },
    canAdminTenant: true,
    capabilities: { membersFromDirectory: false, administersWorkspace: false },
  }),
}));

const agents = vi.hoisted(() => ({
  listEntries: vi.fn(),
  avatarSettings: vi.fn(async () => ({ third_party_avatars_enabled: false })),
}));
const rooms = vi.hoisted(() => ({
  get: vi.fn(),
  addAgents: vi.fn(),
  agentCandidates: vi.fn(),
  removeAgent: vi.fn(),
  list: vi.fn(async () => []),
}));
vi.mock("../../data/clients", () => ({ agentDirectory: agents, roomsClient: rooms }));

const client = vi.hoisted(() => ({
  listChatMembers: vi.fn(),
  removeChatMember: vi.fn(),
  removeChatAgent: vi.fn(),
  addChatAgent: vi.fn(),
  addChatMember: vi.fn(),
  listAgentCandidates: vi.fn(),
  listWorkspaceMembers: vi.fn(),
}));
vi.mock("./webChatClient", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./webChatClient")>()),
  webChatsClient: client,
}));

// The conversation itself is Console's, tested there.
vi.mock("@switch-console/chat-ui/components/chat-panel", () => ({
  ChatPanel: () => <div data-testid="chat-panel" />,
  useAgentActivities: () => [],
}));

function groupChat(overrides: Partial<ChatSummary> = {}): ChatSummary {
  return {
    roomId: "r1",
    name: "Bug Triage",
    channelType: "channel_private",
    bridgeType: null,
    channelName: null,
    agents: [
      {
        id: "a1",
        name: "triage",
        displayName: "Triage Assistant",
        iconUrl: null,
        provider: null,
        alias: null,
        ownerName: null,
        ownedByViewer: true,
      },
    ],
    canManage: true,
    ownsAgent: true,
    memberUserIds: ["me", "u2"],
    memberCount: 2,
    unreadCount: 0,
    lastMessage: null,
    ...overrides,
  };
}

function renderRoom(chat: ChatSummary) {
  const chats = {
    userId: "me",
    chat: (id: string) => (id === chat.roomId ? chat : undefined),
    refreshSummaries: vi.fn(async () => {}),
    dropAgent: vi.fn(),
    archived: new Map(),
  } as unknown as ChatsStore;
  return render(
    withChatHost(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <RoomChat serverId="web" roomId={chat.roomId} />
        </MemoryRouter>
      </QueryClientProvider>,
      { chats },
    ),
  );
}

beforeEach(() => {
  agents.listEntries.mockResolvedValue([
    { id: "a1", name: "triage", display_name: "Triage Assistant", owner_id: "me" },
  ]);
  rooms.get.mockResolvedValue({
    agent_ids: ["a1"],
    agent_statuses: { a1: "live" },
    roles: [],
    connected_user_names: [],
    can_manage: true,
    viewer_is_member: true,
    can_attach: true,
    can_unlink: true,
  });
  client.listChatMembers.mockResolvedValue([
    { userId: "me", name: "Admin", isOwner: true },
    { userId: "u2", name: "Ada", isOwner: false },
  ]);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("RoomChat", () => {
  it("shows the room's name, kind and who is in it beside the chat", async () => {
    renderRoom(groupChat());
    expect(screen.getByText("Bug Triage")).toBeTruthy();
    expect(screen.getByText("Group chat")).toBeTruthy();
    const agents = within(screen.getByRole("region", { name: "Agents" }));
    expect(agents.getByText("Triage Assistant")).toBeTruthy();
    const people = within(screen.getByRole("region", { name: "People" }));
    expect(await people.findByText("Ada")).toBeTruthy();
    expect(people.getByText("owner")).toBeTruthy();
    expect(screen.getByTestId("chat-panel")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Configuration" })).toBeTruthy();
  });

  it("lets whoever manages a group chat take a person out", async () => {
    client.removeChatMember.mockResolvedValue(undefined);
    renderRoom(groupChat());
    fireEvent.click(await screen.findByRole("button", { name: "Ada in this room" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Remove from room" }));
    await waitFor(() => expect(client.removeChatMember).toHaveBeenCalledWith("r1", "u2"));
  });

  it("offers adding participants to a group chat made in Switch, and adds the picks together", async () => {
    agents.listEntries.mockResolvedValue([
      { id: "a1", name: "triage", display_name: "Triage Assistant", owner_id: "me" },
      { id: "a2", name: "scribe", display_name: "Scribe", owner_id: "me" },
      { id: "a3", name: "other", display_name: "Not Allowed", owner_id: "x" },
    ]);
    client.listAgentCandidates.mockResolvedValue(["a2"]);
    client.listWorkspaceMembers.mockResolvedValue([
      { userId: "u2", name: "Ada", email: null, serviceAccount: false },
      { userId: "u3", name: "Grace", email: "grace@example.com", serviceAccount: false },
    ]);
    client.addChatAgent.mockResolvedValue(undefined);
    client.addChatMember.mockResolvedValue([]);
    renderRoom(groupChat());
    fireEvent.click(await screen.findByRole("button", { name: "Add participants" }));
    const dialog = within(await screen.findByRole("dialog"));
    const field = dialog.getByRole("combobox", { name: "Add agents or people" });
    fireEvent.focus(field);
    fireEvent.click(await screen.findByRole("option", { name: /Scribe/ }));
    fireEvent.focus(field);
    fireEvent.click(await screen.findByRole("option", { name: /Grace/ }));
    expect(screen.queryByRole("option", { name: /Not Allowed/ })).toBeNull();
    expect(screen.queryByRole("option", { name: /Ada/ })).toBeNull();
    expect(dialog.getByText(/Ask a workspace admin to invite them/)).toBeTruthy();
    fireEvent.click(dialog.getByRole("button", { name: "Add 2" }));
    await waitFor(() => expect(client.addChatMember).toHaveBeenCalledWith("r1", "u3"));
    expect(client.addChatAgent).toHaveBeenCalledWith("r1", "a2");
  });

  it("keeps a refused pick picked and says why", async () => {
    agents.listEntries.mockResolvedValue([
      { id: "a1", name: "triage", display_name: "Triage Assistant", owner_id: "me" },
      { id: "a2", name: "scribe", display_name: "Scribe", owner_id: "me" },
    ]);
    client.listAgentCandidates.mockResolvedValue(["a2"]);
    client.listWorkspaceMembers.mockResolvedValue([]);
    client.addChatAgent.mockRejectedValue(new Error("Scribe is busy"));
    renderRoom(groupChat());
    fireEvent.click(await screen.findByRole("button", { name: "Add participants" }));
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.focus(dialog.getByRole("combobox", { name: "Add agents or people" }));
    fireEvent.click(await screen.findByRole("option", { name: /Scribe/ }));
    fireEvent.click(dialog.getByRole("button", { name: "Add" }));
    expect(await dialog.findByText(/Scribe was not added/)).toBeTruthy();
    expect(dialog.getByRole("button", { name: "Remove Scribe" })).toBeTruthy();
  });

  it("adds to a room on a messaging app only the agents the viewer may invite", async () => {
    agents.listEntries.mockResolvedValue([
      { id: "a1", name: "triage", display_name: "Triage Assistant", owner_id: "me" },
      { id: "a2", name: "scribe", display_name: "Scribe", owner_id: "me" },
      { id: "a3", name: "other", display_name: "Not Allowed", owner_id: "x" },
    ]);
    rooms.agentCandidates.mockResolvedValue(["a2"]);
    rooms.addAgents.mockResolvedValue(undefined);
    renderRoom(groupChat({ bridgeType: "slack" }));
    fireEvent.click(await screen.findByRole("button", { name: "Add agents" }));
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.focus(dialog.getByRole("combobox", { name: "Add agents or people" }));
    fireEvent.click(await screen.findByRole("option", { name: /Scribe/ }));
    expect(screen.queryByRole("option", { name: /Not Allowed/ })).toBeNull();
    expect(dialog.queryByText(/Don.t see someone/)).toBeNull();
    fireEvent.click(dialog.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(rooms.addAgents).toHaveBeenCalledWith("r1", ["a2"], []));
    expect(rooms.agentCandidates).toHaveBeenCalledWith("r1");
    expect(client.listWorkspaceMembers).not.toHaveBeenCalled();
  });

  it("lets whoever manages a group chat take an agent out", async () => {
    client.removeChatAgent.mockResolvedValue(undefined);
    renderRoom(groupChat());
    fireEvent.click(await screen.findByRole("button", { name: "Triage Assistant in this room" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Remove from room" }));
    await waitFor(() => expect(client.removeChatAgent).toHaveBeenCalledWith("r1", "a1"));
  });

  it("offers no adding or removing to someone who may not manage the chat", async () => {
    renderRoom(groupChat({ canManage: false }));
    expect(await screen.findByText("Ada")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Add participants" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Ada in this room" })).toBeNull();
  });

  it("shows an agent's presence as its dot, with no status line", async () => {
    rooms.get.mockResolvedValue({
      agent_ids: ["a1"],
      agent_statuses: { a1: "disconnected" },
      roles: [{ name: "triager", held_by: ["triage"] }],
      connected_user_names: [],
      can_manage: true,
    });
    renderRoom(groupChat());
    const agents = within(screen.getByRole("region", { name: "Agents" }));
    expect(await agents.findByText("triager")).toBeTruthy();
    expect(agents.getByText(/Disconnected/).className).toContain("sr-only");
  });

  it("lists the people seen in a room on a messaging app", async () => {
    rooms.get.mockResolvedValue({
      agent_ids: ["a1"],
      agent_statuses: {},
      roles: [],
      connected_user_names: ["louis"],
      can_manage: false,
    });
    renderRoom(groupChat({ bridgeType: "slack", channelType: "channel_private" }));
    const people = within(screen.getByRole("region", { name: "People seen here" }));
    expect(await people.findByText("louis")).toBeTruthy();
    expect(client.listChatMembers).not.toHaveBeenCalled();
  });

  it("preserves ?room= param when switching tabs on agent page", async () => {
    const chats = {
      userId: "me",
      chat: (id: string) => (id === "r1" ? groupChat() : undefined),
      refreshSummaries: vi.fn(async () => {}),
      dropAgent: vi.fn(),
      archived: new Map(),
    } as unknown as ChatsStore;
    render(
      withChatHost(
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter initialEntries={["/chats/agents/a1?room=r1"]}>
            <Routes>
              <Route path="*" element={
                <>
                  <RoomChat serverId="web" roomId="r1" />
                  <LocationDisplay />
                </>
              } />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
        { chats },
      ),
    );
    const resourcesTab = screen.getByRole("button", { name: "Resources" });
    fireEvent.click(resourcesTab);
    await waitFor(() => {
      const location = screen.getByTestId("location");
      expect(location.textContent).toContain("room=r1");
      expect(location.textContent).toContain("tab=resources");
    });
  });
});
