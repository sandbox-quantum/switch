import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { directChatsFor } from "@switch-console/chat-ui/components/direct-chats";
import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import { ChatsStore } from "@switch-console/switch-client/stores/chats-store";
import { withChatHost } from "@switch-console/chat-ui/testing";
import { QueryClient, QueryClientProvider, focusManager } from "@tanstack/react-query";
import { type InitialEntry, MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentListEntry } from "@switch-console/switch-client/contracts/agents";
import { chatsScope, rememberChatsLocation, rememberedChatsLocation } from "../../data/chatsLanding";
import { clickOutsideDialog } from "../../test/clickOutsideDialog";
import { servedProvider } from "../../test/servedProviders";
import { platformLabel } from "../../theme/format";
import type { ManagedAgent } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import { OWNER_ONLY_POLICY } from "@switch-console/switch-client/contracts/addressing";
import { providersQueryClient } from "../ai-providers/DeviceProviders";
import ChatsPage from "./ChatsPage";
import type { WebChats } from "./webChats";
import { WEB_SERVER_ID } from "./webServer";

const messaging = vi.hoisted(() => ({
  allExternalUsers: vi.fn(async () => []),
  bridges: vi.fn(async () => []),
  myIdentities: vi.fn(async () => []),
}));
const agents = vi.hoisted(() => ({
  listEntries: vi.fn(),
  get: vi.fn(),
}));
const rooms = vi.hoisted(() => ({
  get: vi.fn(async (): Promise<unknown> => null),
  listActive: vi.fn(),
  listWithArchived: vi.fn(async (): Promise<unknown[]> => []),
}));
vi.mock("../../data/clients", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../data/clients")>()),
  messagingClient: messaging,
  agentDirectory: agents,
  roomsClient: {
    get: rooms.get,
    list: (options: { includeArchived: boolean }) =>
      options.includeArchived ? rooms.listWithArchived() : rooms.listActive(),
    agentCandidates: vi.fn(async () => null),
  },
  roomGroupsClient: { list: vi.fn(async () => []) },
}));
const features = vi.hoisted(() => ({ value: {} as Record<string, boolean> }));
const auth = vi.hoisted(() => ({ canAdminTenant: false }));
vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "me" },
    session: { tenant: { id: "t1" }, user: { id: "me", name: "Ada", email: null } },
    canAdminTenant: auth.canAdminTenant,
    capabilities: { features: features.value },
  }),
}));

const ready = vi.hoisted(() => ({
  value: { state: "none", provider: null } as { state: string; provider: { id: string; label: string } | null },
}));
vi.mock("../get-started/readyProvider", () => ({ useReadyProvider: () => ready.value }));

const client = vi.hoisted(() => ({
  addChatMember: vi.fn(async () => []),
  createChat: vi.fn(),
  listWorkspaceMembers: vi.fn(async () => []),
  listAgentCandidates: vi.fn(async () => ["a1", "a2"]),
  listChatMembers: vi.fn(async () => []),
}));
vi.mock("./webChatClient", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./webChatClient")>()),
  webChatsClient: client,
}));

const web = vi.hoisted(() => ({ current: null as WebChats | null }));
vi.mock("./WebChatHost", () => ({
  useWebChats: () => web.current,
  WEB_PARTICIPANT_MARKS: {
    AgentAvatar: ({ name }: { name: string }) => <span>{name[0]}</span>,
    useAgentAccent: () => null,
  },
  useWebBridgeIcons: () => ({ BridgeIcon: () => null, hasBridgeIcon: () => false }),
}));

// The chat itself is Console's, tested there; here it only has to be the one opened.
vi.mock("@switch-console/chat-ui/components/chat-panel", () => ({
  ChatPanel: ({ roomId }: { roomId: string }) => <div data-testid="chat-panel">{roomId}</div>,
  useAgentActivities: () => [],
}));

vi.mock("./AgentSettingsView", () => ({
  AgentSettingsView: ({ runForOwner }: { runForOwner: { owner_name: string } | null }) => (
    <div data-testid="agent-settings">Agent Settings{runForOwner && ` run for ${runForOwner.owner_name}`}</div>
  ),
  AgentConnectorsView: () => <div data-testid="agent-connectors">Agent Connectors</div>,
}));
vi.mock("./AgentSecretsView", () => ({
  AgentSecretsView: () => <div data-testid="agent-secrets">Agent Secrets</div>,
}));

const create = vi.fn();

function agent(id: string, name: string, owner: string): AgentListEntry {
  return {
    id,
    name,
    display_name: null,
    icon_url: null,
    description: "",
    owner_id: owner,
    owner_name: owner === "me" ? "Ada" : "Bob",
    status: "online",
    device: null,
  } as unknown as AgentListEntry;
}

function chat(roomId: string, agentId: string, overrides: Partial<ChatSummary> = {}): ChatSummary {
  return {
    roomId,
    name: roomId,
    channelType: "direct",
    bridgeType: null,
    channelName: null,
    agents: [
      {
        id: agentId,
        name: agentId,
        displayName: null,
        iconUrl: null,
        provider: null,
        alias: null,
        ownerName: null,
        ownedByViewer: true,
      },
    ],
    canManage: true,
    ownsAgent: true,
    memberUserIds: ["me"],
    memberCount: 1,
    unreadCount: 0,
    lastMessage: null,
    ...overrides,
  };
}

function room(id: string, name: string, overrides: Record<string, unknown> = {}) {
  return {
    id,
    name,
    archived: false,
    viewer_is_member: true,
    is_console_chat: false,
    channel_type: "channel_private",
    bridge_type: null,
    bridge_display_name: null,
    created_at: "2026-01-01T00:00:00Z",
    last_message_at: null,
    ...overrides,
  };
}

const sent = (seq: number, day: string) => ({
  seq,
  sentAt: `2026-01-${day}T00:00:00Z`,
  preview: "hi",
  senderName: "Ada",
});

function storeWith(chats: ChatSummary[]): ChatsStore {
  const store = new ChatsStore(
    { timeline: () => ({}) } as unknown as ConstructorParameters<typeof ChatsStore>[0],
    {
      onMessage: () => () => {},
      onSummary: () => () => {},
      onRemoved: () => () => {},
      onState: () => () => {},
      onReset: () => () => {},
    },
  );
  store.serverId = WEB_SERVER_ID;
  store.userId = "me";
  for (const each of chats) store.add(WEB_SERVER_ID, each);
  return store;
}

function Where() {
  const location = useLocation();
  return <span data-testid="where">{location.pathname + location.search}</span>;
}

let queryClient: QueryClient;

function renderAt(path: InitialEntry, store: ChatsStore) {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const directChats = directChatsFor({
    chats: store,
    create,
    scope: () => ({ serverId: WEB_SERVER_ID, userId: "me", workspaceId: "t1" }),
    storage: localStorage,
    newId: () => "new-1",
    moved: () => {},
  });
  web.current = {
    chats: store,
    directChats,
    onChatMade: () => () => {},
    start: () => {},
    stop: () => {},
  } as unknown as WebChats;
  return render(
    withChatHost(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/chats" element={<ChatsPage />} />
            <Route path="/chats/agents/:agentId" element={<ChatsPage />} />
            <Route path="/chats/rooms/:roomId" element={<ChatsPage />} />
            <Route path="/chats/:roomId" element={<ChatsPage />} />
          </Routes>
          <Where />
        </MemoryRouter>
      </QueryClientProvider>,
      {
        chats: store,
        unsavedChat: (roomId) => directChats.unsavedChat(roomId),
        bridgePlatformLabel: (type) => (type ? platformLabel(type) : "messaging app"),
      },
    ),
  );
}

/** Waits for the workspace's messaging apps to be read, and for what they decide to be drawn. */
async function bridgesSettled(status: "success" | "error") {
  await waitFor(() =>
    expect(queryClient.getQueryState(["workspace-bridges", "t1"])?.status).toBe(status),
  );
  await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
}

/** The first button in the Rooms list, by its text. */
function firstRoomsButton(): string | null {
  return within(screen.getByLabelText("Your rooms")).getAllByRole("button")[0].textContent;
}

beforeEach(() => {
  localStorage.clear();
  features.value = {};
  rooms.get.mockResolvedValue(null);
  auth.canAdminTenant = false;
  ready.value = { state: "none", provider: null };
  vi.spyOn(managementClient, "managedAgents").mockResolvedValue([]);
  messaging.bridges.mockResolvedValue([]);
  agents.listEntries.mockResolvedValue([
    agent("a1", "notes-helper", "me"),
    agent("a2", "researcher", "me"),
    agent("a3", "someone-elses", "u2"),
    agent("a4", "shared-helper", "u2"),
  ]);
  rooms.listActive.mockResolvedValue([
    room("ops", "Ops room", { last_message_at: "2026-01-03T00:00:00Z", bridge_type: "slack" }),
    room("old", "Old room", { last_message_at: "2026-01-01T00:00:00Z" }),
    room("theirs", "Not mine", { viewer_is_member: false }),
    room("c1", "c1", { is_console_chat: true, channel_type: "direct" }),
  ]);
  agents.get.mockResolvedValue({
    rooms: [
      { room_id: "ops", room_name: "Ops room", archived: false, status: "live", room_role: null },
    ],
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ChatsPage", () => {
  it("lists only the person's own agents, newest direct chat first", async () => {
    renderAt(
      "/chats",
      storeWith([
        chat("c-old", "a1", { lastMessage: sent(1, "01") }),
        chat("c-new", "a2", { lastMessage: sent(2, "02"), unreadCount: 3 }),
      ]),
    );
    const list = await screen.findByLabelText("Your agents");
    await waitFor(() => expect(within(list).getAllByTitle(/./)).toHaveLength(2));
    expect(
      within(list)
        .getAllByTitle(/./)
        .map((row) => row.getAttribute("title")),
    ).toEqual(["researcher", "notes-helper"]);
    expect(within(list).getByLabelText("3 unread")).toBeTruthy();
  });

  it("leaves another person's agent out, even one the person has a chat with, admin or not", async () => {
    auth.canAdminTenant = true;
    renderAt("/chats", storeWith([chat("c-theirs", "a4", { lastMessage: sent(2, "02") })]));
    const list = await screen.findByLabelText("Your agents");
    await waitFor(() => expect(within(list).getAllByTitle(/./)).toHaveLength(2));
    expect(within(list).queryByTitle("shared-helper")).toBeNull();
    expect(within(list).queryByTitle("someone-elses")).toBeNull();
  });

  it("opens the first agent, and with it its latest chat, when nothing is open", async () => {
    renderAt(
      "/chats",
      storeWith([
        chat("c-old", "a1", { lastMessage: sent(1, "01") }),
        chat("c-new", "a2", { lastMessage: sent(2, "02") }),
      ]),
    );
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a2"));
    expect((await screen.findByTestId("chat-panel")).textContent).toBe("c-new");
  });

  it("shows an agent's direct chats and rooms, with its newest chat open", async () => {
    renderAt(
      "/chats/agents/a1",
      storeWith([
        chat("c1", "a1", { name: "Monday", lastMessage: sent(1, "01") }),
        chat("c2", "a1", { name: "Tuesday", lastMessage: sent(2, "02") }),
      ]),
    );
    await waitFor(() => expect(screen.getByText("Ops room")).toBeTruthy());
    expect(screen.getByRole("heading", { name: "notes-helper" })).toBeTruthy();
    expect(screen.getByText("Your agent")).toBeTruthy();
    expect(screen.getByTestId("chat-panel").textContent).toBe("c2");

    fireEvent.click(screen.getByLabelText("Open chat Monday"));
    expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=c1");
    expect(screen.getByTestId("chat-panel").textContent).toBe("c1");
  });

  it("says a room the person is not in is not one of their chats", async () => {
    renderAt("/chats/agents/a1", storeWith([chat("c1", "a1")]));
    fireEvent.click(await screen.findByText("Ops room"));
    expect(await screen.findByText("This room isn't one of your chats")).toBeTruthy();
    expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?room=ops");
  });

  it("says a room the server will not show them is not found, rather than someone else's", async () => {
    const { ApiError } = await import("../../data/gatewayCall");
    rooms.get.mockRejectedValue(new ApiError(404, { detail: "Room not found" }, "Room not found"));
    renderAt("/chats/rooms/private-room", storeWith([]));
    expect(screen.queryByText("This room isn't one of your chats")).toBeNull();
    expect(await screen.findByText("Room not found")).toBeTruthy();
    expect(screen.queryByText("This room isn't one of your chats")).toBeNull();
    expect(screen.queryByRole("link", { name: "Open the room's page" })).toBeNull();
    // Not asked again: a room that isn't there stays that way.
    expect(rooms.get).toHaveBeenCalledTimes(1);
  });

  it("starts an agent with no direct chat on an unsaved one, made only on its first message", async () => {
    renderAt("/chats/agents/a2", storeWith([]));
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe(
        "/chats/agents/a2?chat=unsaved-chat%3Anew-1",
      ),
    );
    expect(screen.getByText("Draft")).toBeTruthy();
    expect(screen.getByTestId("chat-panel").textContent).toBe("unsaved-chat:new-1");
    expect(create).not.toHaveBeenCalled();
  });

  it("opens a chat linked by its room on its agent's page", async () => {
    renderAt("/chats/c1", storeWith([chat("c1", "a1")]));
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1?chat=c1"),
    );
  });

  it("lists every room the person can see under Rooms, in Switch or on a messaging app, newest first", async () => {
    renderAt(
      "/chats",
      storeWith([
        chat("c1", "a1"),
        chat("team", "a2", {
          name: "Team chat",
          channelType: "group",
          lastMessage: sent(5, "05"),
        }),
        chat("standup", "a2", { name: "Slack standup", channelType: "group", bridgeType: "slack" }),
      ]),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Rooms" }));
    const list = await screen.findByLabelText("Your rooms");
    await waitFor(() => expect(within(list).getByText("Old room")).toBeTruthy());
    expect(
      within(list)
        .getAllByRole("generic", { hidden: true })
        .filter((each) => each.getAttribute("title") !== null)
        .map((each) => each.getAttribute("title")),
    ).toEqual(["Team chat", "Ops room", "Not mine", "Old room", "Slack standup"]);
    expect(screen.getByText("New Room")).toBeTruthy();
  });

  it("narrows the Rooms list by name and by where the conversation is", async () => {
    renderAt(
      "/chats?tab=rooms",
      storeWith([
        chat("standup", "a2", { name: "Slack standup", channelType: "group", bridgeType: "slack" }),
      ]),
    );
    const list = await screen.findByLabelText("Your rooms");
    await waitFor(() => expect(within(list).getByText("Old room")).toBeTruthy());
    const titles = () =>
      within(list)
        .getAllByRole("generic", { hidden: true })
        .filter((each) => each.getAttribute("title") !== null)
        .map((each) => each.getAttribute("title"));

    fireEvent.click(within(list).getByRole("button", { name: "Slack" }));
    expect(titles()).toEqual(["Ops room", "Slack standup"]);
    fireEvent.click(within(list).getByRole("button", { name: "Switch" }));
    expect(titles()).not.toContain("Slack standup");
    expect(titles()).toContain("Old room");

    fireEvent.click(within(list).getByRole("button", { name: "All" }));
    fireEvent.change(within(list).getByLabelText("Filter rooms by name"), { target: { value: "old" } });
    expect(titles()).toEqual(["Old room"]);
    fireEvent.change(within(list).getByLabelText("Filter rooms by name"), { target: { value: "zzz" } });
    expect(within(list).getByText("No rooms match the filter.")).toBeTruthy();
  });

  it("leads an admin from a banner above New Room to Messaging apps in settings, to connect one", async () => {
    auth.canAdminTenant = true;
    renderAt("/chats?tab=rooms", storeWith([]));
    const list = await screen.findByLabelText("Your rooms");
    const buttons = within(list).getAllByRole("button");
    const banner = within(list).getByRole("button", { name: "Connect a messaging app" });
    expect(buttons.indexOf(banner)).toBe(0);
    expect(buttons[1].textContent).toBe("New Room");
    fireEvent.click(banner);
    expect(screen.getByTestId("where").textContent).toBe("/settings/messaging-apps");
  });

  it("shows an admin the banner to connect an app before the workspace's apps are read", async () => {
    auth.canAdminTenant = true;
    messaging.bridges.mockReturnValue(new Promise(() => {}));
    renderAt("/chats?tab=rooms", storeWith([]));
    const list = await screen.findByLabelText("Your rooms");
    expect(within(list).getByRole("button", { name: "Connect a messaging app" })).toBeTruthy();
  });

  it("leads a member from the same banner to Messaging apps, to link their account", async () => {
    messaging.bridges.mockResolvedValue([
      { bridge_id: "b1", bridge_type: "slack", display_name: "Acme Slack", status: "active" },
    ] as never);
    renderAt("/chats?tab=rooms", storeWith([]));
    const list = await screen.findByLabelText("Your rooms");
    const banner = await within(list).findByRole("button", {
      name: "Use your agents in Slack",
    });
    expect(within(list).queryByRole("button", { name: "Connect a messaging app" })).toBeNull();
    expect(banner.getAttribute("aria-describedby")).not.toBeNull();
    expect(document.getElementById(banner.getAttribute("aria-describedby")!)?.textContent).toBe(
      "Link your account",
    );
    fireEvent.click(banner);
    expect(screen.getByTestId("where").textContent).toBe("/settings/messaging-apps");
  });

  it("names for a member the apps connected and working, whichever they are", async () => {
    messaging.bridges.mockResolvedValue([
      { bridge_id: "b1", bridge_type: "teams", display_name: "Acme Teams", status: "active" },
      { bridge_id: "b2", bridge_type: "slack", display_name: "Acme Slack", status: "error" },
      { bridge_id: "b3", bridge_type: "telegram", display_name: "example_bot", status: "active" },
    ] as never);
    renderAt("/chats?tab=rooms", storeWith([]));
    const list = await screen.findByLabelText("Your rooms");
    expect(
      await within(list).findByRole("button", {
        name: "Use your agents in Microsoft Teams or Telegram",
      }),
    ).toBeTruthy();
  });

  it("shows a member no banner while no messaging app is connected", async () => {
    renderAt("/chats?tab=rooms", storeWith([]));
    await bridgesSettled("success");
    expect(firstRoomsButton()).toBe("New Room");
  });

  it("shows a member no banner until the workspace's apps are read", async () => {
    messaging.bridges.mockReturnValue(new Promise(() => {}));
    renderAt("/chats?tab=rooms", storeWith([]));
    await screen.findByLabelText("Your rooms");
    expect(messaging.bridges).toHaveBeenCalled();
    expect(firstRoomsButton()).toBe("New Room");
  });

  it("shows a member no banner when the workspace's apps could not be read", async () => {
    messaging.bridges.mockRejectedValue(new Error("down"));
    renderAt("/chats?tab=rooms", storeWith([]));
    await bridgesSettled("error");
    expect(firstRoomsButton()).toBe("New Room");
  });

  it("opens a room on a messaging app in a room's layout, with where its conversation is in place of the chat", async () => {
    rooms.get.mockResolvedValue({
      name: "Slack Team",
      can_manage: false,
      bridge_id: "b1",
      bridge_type: "slack",
      external_channel_url: "https://app.slack.com/client/T123/C456",
    } as never);
    renderAt(
      "/chats/rooms/slack-team",
      storeWith([chat("slack-team", "a2", { name: "Slack Team", channelType: "direct", bridgeType: "slack" })]),
    );
    expect(await screen.findByText(/conversation is on/)).toBeTruthy();
    expect(screen.queryByTestId("chat-panel")).toBeNull();
    expect(screen.queryByText("Open the room's page")).toBeNull();
    const tabs = screen.getByRole("navigation", { name: "Room" });
    expect(within(tabs).getAllByRole("button").map((each) => each.textContent)).toEqual([
      "Chat",
      "Resources",
      "Configuration",
    ]);
    const list = await screen.findByLabelText("Your rooms");
    await waitFor(() => expect(within(list).getByText("Slack Team")).toBeTruthy());
  });

  it("shows the messaging-app panel for a Slack room on an agent page", async () => {
    rooms.get.mockResolvedValue({
      name: "Slack Team",
      can_manage: false,
      bridge_id: "b1",
      bridge_type: "slack",
      external_channel_url: "https://app.slack.com/client/T123/C456",
    } as never);
    renderAt(
      "/chats/agents/a2?room=slack-team",
      storeWith([chat("slack-team", "a2", { name: "Slack Team", channelType: "direct", bridgeType: "slack" })]),
    );
    expect(await screen.findByText(/conversation is on/)).toBeTruthy();
    expect(screen.queryByTestId("chat-panel")).toBeNull();
  });

  it("folds the person's archived rooms under the Rooms list, each opening on its Configuration tab", async () => {
    rooms.listWithArchived.mockResolvedValue([
      room("ops", "Ops room"),
      room("gone", "Retired room", { archived: true }),
      room("theirs-gone", "Not mine either", { archived: true, viewer_is_member: false }),
      room("slack-gone", "Retired Slack room", { archived: true, bridge_type: "slack" }),
    ]);
    renderAt("/chats?tab=rooms", storeWith([]));
    const list = await screen.findByLabelText("Your rooms");
    const fold = await within(list).findByRole("button", { name: "Archived (2)" });
    expect(within(list).queryByText("Retired room")).toBeNull();
    fireEvent.click(fold);
    expect(within(list).queryByText("Not mine either")).toBeNull();
    expect(within(list).getByText("Retired Slack room")).toBeTruthy();
    fireEvent.click(within(list).getByText("Retired room"));
    expect(screen.getByTestId("where").textContent).toBe("/chats/rooms/gone?tab=configuration");
  });

  it("opens a room that is one of the person's chats beside the Rooms list", async () => {
    renderAt(
      "/chats/rooms/team",
      storeWith([chat("team", "a2", { name: "Team chat", channelType: "group" })]),
    );
    await waitFor(() => expect(screen.getByTestId("chat-panel").textContent).toBe("team"));
    expect(screen.getByRole("button", { name: "Rooms" }).getAttribute("aria-pressed")).toBe("true");
  });

  it("lets whoever manages a room on no messaging app join its conversation", async () => {
    rooms.get.mockResolvedValue({
      name: "Launch planning",
      can_manage: true,
      bridge_id: null,
    } as never);
    const store = storeWith([]);
    const refresh = vi.spyOn(store, "refreshSummaries").mockResolvedValue();
    renderAt("/chats/rooms/launch", store);
    fireEvent.click(await screen.findByRole("button", { name: "Join the conversation" }));
    await waitFor(() => expect(client.addChatMember).toHaveBeenCalledWith("launch", "me"));
    expect(refresh).toHaveBeenCalled();
  });

  it("points a room on a messaging app at its channel there", async () => {
    rooms.get.mockResolvedValue({
      name: "Sprint Room",
      can_manage: true,
      bridge_id: "b1",
      bridge_type: "mattermost",
      external_channel_url: "https://chat.example/acme/channels/sprint",
    } as never);
    renderAt("/chats/rooms/sprint", storeWith([]));
    expect(await screen.findByText(/conversation is on/)).toBeTruthy();
    const open = screen.getByRole("link", { name: /^Open in/ });
    expect(open.getAttribute("href")).toBe("https://chat.example/acme/channels/sprint");
  });

  it("opens a Discord channel in the Discord app, with the web page one click away", async () => {
    rooms.get.mockResolvedValue({
      name: "Sprint Room",
      can_manage: true,
      bridge_id: "b1",
      bridge_type: "discord",
      external_channel_url: "https://discord.com/channels/1/2",
    } as never);
    renderAt("/chats/rooms/sprint", storeWith([]));
    expect(await screen.findByText(/conversation is on/)).toBeTruthy();
    const open = screen.getByRole("link", { name: /^Open in discord$/i });
    expect(open.getAttribute("href")).toBe("discord://-/channels/1/2");
    expect(open.getAttribute("target")).toBeNull();
    const browser = screen.getByRole("link", { name: "Open in browser" });
    expect(browser.getAttribute("href")).toBe("https://discord.com/channels/1/2");
    expect(browser.getAttribute("target")).toBe("_blank");
  });

  it("offers no join for a room on a messaging app", async () => {
    rooms.get.mockResolvedValue({
      name: "Town Square",
      can_manage: true,
      bridge_id: "b1",
    } as never);
    renderAt("/chats/rooms/town", storeWith([]));
    await screen.findByText("Town Square");
    expect(screen.queryByRole("button", { name: "Join the conversation" })).toBeNull();
  });

  it("redirects /chats/agents to /chats", async () => {
    agents.listEntries.mockResolvedValue([agent("a1", "A1", "me")]);
    renderAt("/chats/agents", storeWith([]));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/chats"));
  });

  it("redirects /chats/rooms to /chats", async () => {
    agents.listEntries.mockResolvedValue([agent("a1", "A1", "me")]);
    renderAt("/chats/rooms", storeWith([]));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/chats"));
  });

  it("shows chat panel for a chat with an agent not in the loaded list", async () => {
    agents.listEntries.mockResolvedValue([agent("a1", "A1", "me")]);
    renderAt("/chats/room1", storeWith([chat("room1", "a2")]));
    expect(await screen.findByTestId("chat-panel")).toBeTruthy();
    expect(screen.getByTestId("chat-panel").textContent).toBe("room1");
  });

  it("shows status dots for agents with different statuses", async () => {
    const onlineAgent = { ...agent("a1", "online-agent", "me"), status: "online" as const };
    const offlineAgent = { ...agent("a2", "offline-agent", "me"), status: "offline" as const };
    const notTrackedAgent = { ...agent("a3", "not-tracked-agent", "me"), status: "not_tracked" as const };
    agents.listEntries.mockResolvedValue([onlineAgent, offlineAgent, notTrackedAgent]);
    renderAt("/chats", storeWith([]));
    const list = await screen.findByLabelText("Your agents");
    expect(within(list).getByLabelText("Online")).toBeTruthy();
    expect(within(list).getByLabelText("Offline")).toBeTruthy();
    expect(within(list).getByLabelText("Not tracked")).toBeTruthy();
  });

  it("deep link to settings section does not auto-start a chat", async () => {
    const a1 = agent("a1", "Agent One", "me");
    agents.listEntries.mockResolvedValue([a1]);
    agents.get.mockResolvedValue({
      ...a1,
      addressing_policy: OWNER_ONLY_POLICY,
      mid_turn_delivery: "queue",
      known_agent_type: null,
      description: "",
      can_manage: true,
      can_widen_addressing: true,
      can_change_manage_agents: true,
      can_grant_services: true,
      can_rename: true,
      can_edit_options: false,
      can_transfer: false,
      transfer_blocked_reason: null,
      manager: null,
      service_connections: [],
      sessions: [],
      rooms: [],
      tools: [],
      models: [],
      children: [],
    });
    renderAt("/chats/agents/a1?section=settings", storeWith([]));
    await screen.findByRole("toolbar", { name: "Agent" });
    await screen.findByTestId("agent-settings");
    const where = screen.getByTestId("where").textContent;
    expect(where).not.toContain("unsaved-chat");
    expect(where).toContain("section=settings");
  });

  describe("what the Chats rail item comes back to", () => {
    const scope = chatsScope("me", "t1")!;

    it("is the chat last opened", async () => {
      renderAt(
        "/chats/agents/a1",
        storeWith([
          chat("c1", "a1", { name: "Monday", lastMessage: sent(1, "01") }),
          chat("c2", "a1", { name: "Tuesday", lastMessage: sent(2, "02") }),
        ]),
      );
      fireEvent.click(await screen.findByLabelText("Open chat Monday"));
      await waitFor(() => expect(rememberedChatsLocation(scope)).toBe("/chats/agents/a1?chat=c1"));
    });

    it("is the agent opened by default when nothing was open", async () => {
      renderAt("/chats", storeWith([chat("c1", "a2", { lastMessage: sent(1, "01") })]));
      await waitFor(() => expect(rememberedChatsLocation(scope)).toBe("/chats/agents/a2"));
    });

    it("leaves out the New room dialog and the list asked for, keeping the list itself", async () => {
      renderAt("/chats?tab=rooms&new=room", storeWith([]));
      await screen.findByRole("dialog");
      expect(rememberedChatsLocation(scope)).toBe("/chats");
      expect(localStorage.getItem("gateway.chats.tab")).toBe("rooms");
    });

    it("keeps the list that shows beside a room or agent opened from a link", async () => {
      renderAt(
        "/chats/rooms/team",
        storeWith([chat("team", "a2", { name: "Team chat", channelType: "group" })]),
      );
      await waitFor(() => expect(screen.getByTestId("chat-panel").textContent).toBe("team"));
      expect(localStorage.getItem("gateway.chats.tab")).toBe("rooms");
      cleanup();

      renderAt("/chats/agents/a1", storeWith([chat("c1", "a1")]));
      await waitFor(() => expect(localStorage.getItem("gateway.chats.tab")).toBe("agents"));
    });

    it("opens the agent's newest chat in place of one since deleted", async () => {
      rememberChatsLocation(scope, "/chats/agents/a1", "?chat=deleted");
      renderAt(
        rememberedChatsLocation(scope),
        storeWith([
          chat("c1", "a1", { lastMessage: sent(1, "01") }),
          chat("c2", "a1", { lastMessage: sent(2, "02") }),
        ]),
      );
      await waitFor(() => expect(screen.getByTestId("chat-panel").textContent).toBe("c2"));
    });

    it("goes back to Chats itself once the agent open there is gone", async () => {
      rememberChatsLocation(scope, "/chats/agents/gone", "?chat=c9");
      renderAt(rememberedChatsLocation(scope), storeWith([]));
      await screen.findByText("There's no agent here, or you can't see it.");
      await waitFor(() => expect(rememberedChatsLocation(scope)).toBe("/chats"));
    });
  });

  describe("management of the agent on its page", () => {
    // `body` is what the person's managed agents list answers. Asking for the
    // one agent is answered as Switch answers it for an agent it does not run.
    function managementAnswers(status: number, body: unknown, hosted = { available: false, machines: [] }) {
      vi.mocked(managementClient.managedAgents).mockRestore();
      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) =>
          url === "/gateway/management/agents"
            ? new Response(JSON.stringify(body), { status })
            : url === "/gateway/management/agents/a1"
              ? new Response(JSON.stringify({ error: { code: "not_found", message: "Managed agent not found" } }), {
                  status: 404,
                })
              : url === "/gateway/hosted-machines"
                ? new Response(JSON.stringify(hosted), { status: 200 })
                : new Response("[]", { status: 200 }),
        ),
      );
    }

    const managedA1 = {
      agent_id: "a1",
      name: "notes-helper",
      controller_id: "m1",
      controller_name: "Laptop",
      desired_state: "running",
      definition: { provider: "claude", directory: null },
    };

    afterEach(() => vi.unstubAllGlobals());

    it("asks for no management of an agent Switch does not run, and shows no error or actions", async () => {
      managementAnswers(200, [{ ...managedA1, agent_id: "other" }]);
      renderAt("/chats/agents/a1", storeWith([chat("c1", "a1")]));
      await screen.findByRole("toolbar", { name: "Agent" });
      await waitFor(() => expect(fetch).toHaveBeenCalledWith("/gateway/management/agents", expect.anything()));
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(fetch).not.toHaveBeenCalledWith("/gateway/management/agents/a1", expect.anything());
      expect(screen.queryByText(/Could not read agent management status/)).toBeNull();
      expect(screen.queryByRole("button", { name: /Turn (on|off) agent/ })).toBeNull();
      expect(screen.queryByRole("button", { name: "Change device or AI provider…" })).toBeNull();
    });

    it("says so when the management status cannot be read", async () => {
      managementAnswers(503, {
        error: { code: "unavailable", message: "Switch is restarting.", retryable: true },
      });
      renderAt("/chats/agents/a1", storeWith([chat("c1", "a1")]));
      expect(
        await screen.findByText("Could not read agent management status: Switch is restarting."),
      ).toBeTruthy();
    });

    it("offers turning the agent on or off and moving it when Switch runs it", async () => {
      managementAnswers(200, [managedA1]);
      renderAt("/chats/agents/a1", storeWith([chat("c1", "a1")]));
      expect(await screen.findByRole("button", { name: "Turn off agent" })).toBeTruthy();
      expect(await screen.findByRole("button", { name: "Change device or AI provider…" })).toBeTruthy();
      expect(fetch).toHaveBeenCalledWith("/gateway/management/agents", expect.anything());
      expect(screen.queryByText(/Could not read agent management status/)).toBeNull();
    });

    it("offers Secrets on the owner's agent Switch runs, only with agent secrets on", async () => {
      managementAnswers(200, [managedA1]);
      features.value = { agent_secrets: true };
      renderAt("/chats/agents/a1?section=secrets", storeWith([chat("c1", "a1")]));
      expect(await screen.findByRole("button", { name: "Secrets" })).toBeTruthy();
      expect(await screen.findByTestId("agent-secrets")).toBeTruthy();
      cleanup();

      features.value = {};
      renderAt("/chats/agents/a1?section=secrets", storeWith([chat("c1", "a1")]));
      expect(await screen.findByRole("button", { name: "Turn off agent" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Secrets" })).toBeNull();
      expect(screen.queryByTestId("agent-secrets")).toBeNull();
    });

    describe("on someone else's agent", () => {
      const runForBob = { ...managedA1, agent_id: "a3", owner_id: "u2", owner_name: "Bob", can_edit: false, can_delete: true };

      function theirAgent(
        canManage: boolean,
        device: AgentListEntry["device"],
        canDelete: boolean = canManage,
      ) {
        const a3 = {
          ...agent("a3", "someone-elses", "u2"),
          can_manage: canManage,
          can_delete: canDelete,
          device,
        };
        agents.listEntries.mockResolvedValue([a3]);
        agents.get.mockResolvedValue({ ...a3, rooms: [] });
        features.value = { agent_management: true };
        vi.stubGlobal(
          "fetch",
          vi.fn(async (url: string) =>
            url === "/gateway/management/workspace"
              ? new Response(JSON.stringify({ devices: [], managed_agents: [runForBob], operations: [] }), { status: 200 })
              : url === "/gateway/hosted-machines"
                ? new Response(JSON.stringify({ available: false, machines: [] }), { status: 200 })
                : new Response("[]", { status: 200 }),
          ),
        );
      }

      it("names its owner, and shows the platform operator who runs it, with no owner's action", async () => {
        theirAgent(true, { id: "m2", name: "bob-laptop", owner_name: "Bob", removed: false });
        renderAt("/chats/agents/a3?section=settings", storeWith([]));
        expect(await screen.findByText("Agent Settings run for Bob")).toBeTruthy();
        expect(screen.getByText("Owned by Bob")).toBeTruthy();
        expect(screen.queryByText("Your agent")).toBeNull();
        expect(fetch).not.toHaveBeenCalledWith("/gateway/management/agents", expect.anything());
        expect(screen.queryByRole("button", { name: /Turn (on|off) agent/ })).toBeNull();
        expect(screen.queryByRole("button", { name: "Change device or AI provider…" })).toBeNull();
      });

      it("finds a workspace admin the managed agent they may delete, and nothing more", async () => {
        theirAgent(false, { id: "m2", name: "bob-laptop", owner_name: "Bob", removed: false }, true);
        renderAt("/chats/agents/a3?section=settings", storeWith([]));
        expect(await screen.findByText("Agent Settings run for Bob")).toBeTruthy();
        expect(fetch).toHaveBeenCalledWith("/gateway/management/workspace", expect.anything());
        expect(fetch).not.toHaveBeenCalledWith("/gateway/management/agents", expect.anything());
        expect(screen.queryByRole("button", { name: /Turn (on|off) agent/ })).toBeNull();
        expect(screen.queryByRole("button", { name: "Change device or AI provider…" })).toBeNull();
      });

      it("offers no Secrets on someone else's agent, even with agent secrets on", async () => {
        theirAgent(true, { id: "m2", name: "bob-laptop", owner_name: "Bob", removed: false });
        features.value = { agent_management: true, agent_secrets: true };
        renderAt("/chats/agents/a3?section=secrets", storeWith([]));
        expect(await screen.findByRole("toolbar", { name: "Agent" })).toBeTruthy();
        await new Promise((resolve) => setTimeout(resolve, 0));
        expect(screen.queryByRole("button", { name: "Secrets" })).toBeNull();
        expect(screen.queryByTestId("agent-secrets")).toBeNull();
      });

      it("asks nothing of agent management for someone who may not manage it", async () => {
        theirAgent(false, null);
        renderAt("/chats/agents/a3?section=settings", storeWith([]));
        await screen.findByTestId("agent-settings");
        expect(screen.getByText("Owned by Bob")).toBeTruthy();
        await new Promise((resolve) => setTimeout(resolve, 0));
        expect(screen.getByTestId("agent-settings").textContent).toBe("Agent Settings");
        expect(fetch).not.toHaveBeenCalledWith("/gateway/management/workspace", expect.anything());
        expect(fetch).not.toHaveBeenCalledWith("/gateway/management/agents", expect.anything());
      });
    });

    function placementAnswers(hosted: { available: boolean; machines: unknown[] }) {
      vi.mocked(managementClient.managedAgents).mockRestore();
      const controller = (id: string, name: string, providers: string[]) => ({
        id,
        kind: "console",
        name,
        description: null,
        state: "online",
        status: {
          providers: providers.map((provider) => ({ provider, installed: true, auth: "ok", auth_problem: null })),
        },
        can_edit: true,
        can_remove: true,
      });
      const answers: Record<string, unknown> = {
        "/gateway/management/agents": [managedA1],
        "/gateway/management/agents/a1": managedA1,
        "/gateway/management/controllers": [controller("m1", "Laptop", ["claude"]), controller("m2", "Studio", ["codex"])],
        "/gateway/management/providers": {
          providers: [servedProvider("claude", "Claude Code"), servedProvider("codex", "Codex")],
        },
        "/gateway/hosted-machines": hosted,
      };
      const fetchMock = vi.fn(
        async (url: string, _init?: RequestInit) => new Response(JSON.stringify(answers[url] ?? []), { status: 200 }),
      );
      vi.stubGlobal("fetch", fetchMock);
      return fetchMock;
    }

    it("changes the device and the provider together with one save", async () => {
      const fetchMock = placementAnswers({ available: false, machines: [] });
      renderAt("/chats/agents/a1", storeWith([chat("c1", "a1")]));
      fireEvent.click(await screen.findByRole("button", { name: "Change device or AI provider…" }));
      const dialog = await screen.findByRole("dialog");
      const studio = await within(dialog).findByRole("radio", { name: /Studio/ });
      expect(studio.textContent).toContain("No Claude Code here: runs with Codex instead.");
      fireEvent.click(studio);
      fireEvent.click(within(dialog).getByRole("button", { name: "Next" }));
      expect(within(dialog).getByRole("radio", { name: /Codex/ }).getAttribute("aria-checked")).toBe("true");
      fireEvent.click(within(dialog).getByRole("button", { name: "Move and switch to Codex" }));
      await waitFor(() =>
        expect(fetchMock).toHaveBeenCalledWith("/gateway/management/agents/a1", expect.objectContaining({ method: "PATCH" })),
      );
      const patch = fetchMock.mock.calls.find(
        ([url, init]) => url === "/gateway/management/agents/a1" && init?.method === "PATCH",
      );
      const body = JSON.parse(String(patch?.[1]?.body));
      expect(body.controller_id).toBe("m2");
      expect(body.definition).toMatchObject({ provider: "codex", model: null, advanced_config: {} });
    });

    it("offers only the device it runs on where Switch runs agents on Switch Cloud, as New agent does", async () => {
      placementAnswers({ available: true, machines: [] });
      renderAt("/chats/agents/a1", storeWith([chat("c1", "a1")]));
      fireEvent.click(await screen.findByRole("button", { name: "Change device or AI provider…" }));
      const dialog = await screen.findByRole("dialog");
      await within(dialog).findByRole("radio", { name: /Laptop/ });
      expect(within(dialog).getAllByRole("radio")).toHaveLength(1);
    });
  });
});

describe("an agent whose cloud device wakes", () => {
  const machine = (awake: boolean) => ({
    machine_id: "cm1",
    controller_id: "m1",
    backend: "box",
    state: awake ? "ready" : "stopped",
    desired_state: awake ? "running" : "stopped",
    stop_reason: awake ? null : "idle",
    stopped_by_admin: false,
    sleeping: !awake,
    revision: 3,
    retain_until: null,
    heartbeat_at: null,
    agents: ["a1"],
  });
  const onCloud = (status: "online" | "offline") =>
    ({
      ...agent("a1", "notes-helper", "me"),
      status,
      device: { id: "m1", name: "Switch Cloud", owner_name: "Ada", removed: false },
    }) as AgentListEntry;

  afterEach(() => {
    vi.unstubAllGlobals();
    features.value = {};
    providersQueryClient.clear();
  });

  it("reads the agent list again as soon as the device is back, so it doesn't read offline", async () => {
    let awake = false;
    features.value = { hosted_agents: true };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) =>
        url === "/gateway/hosted-machines"
          ? new Response(JSON.stringify({ available: true, machines: [machine(awake)] }), { status: 200 })
          : new Response("[]", { status: 200 }),
      ),
    );
    agents.listEntries.mockResolvedValue([onCloud("offline")]);
    renderAt("/chats/agents/a1", storeWith([chat("c1", "a1")]));
    // The agent's line under its name: where it runs, and how it is.
    const line = () => screen.getByText(/Switch Cloud/).closest("button")?.parentElement?.textContent ?? "";
    await waitFor(() => expect(line()).toMatch(/Asleep/));
    const reads = agents.listEntries.mock.calls.length;

    awake = true;
    agents.listEntries.mockResolvedValue([onCloud("online")]);
    await act(async () => {
      await providersQueryClient.invalidateQueries({ queryKey: ["cloud-rests"] });
    });

    await waitFor(() => expect(agents.listEntries.mock.calls.length).toBeGreaterThan(reads));
    await waitFor(() => expect(line()).not.toMatch(/Asleep|Offline/));
  });
});

describe("the New room dialog", () => {
  // The room it opens is read like any other; this one has nothing in it yet.
  beforeEach(() => rooms.get.mockResolvedValue(null));
  afterEach(() => vi.restoreAllMocks());

  const made = (roomId: string, agentId: string) =>
    chat(roomId, agentId, { name: "design-review", channelType: "group" });

  async function createIn(dialog: HTMLElement, name: string) {
    fireEvent.change(within(dialog).getByPlaceholderText("Name this room"), {
      target: { value: name },
    });
    const create = within(dialog).getByRole("button", { name: "Create room" });
    await waitFor(() => expect((create as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(create);
  }

  it("opens from the Rooms list in place, and opens the room it makes in Chats", async () => {
    client.createChat.mockResolvedValue(made("r-new", "a2"));
    renderAt("/chats?tab=rooms", storeWith([]));
    fireEvent.click(await screen.findByText("New Room"));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("New room")).toBeTruthy();
    expect(screen.getByTestId("where").textContent).toBe("/chats?tab=rooms");

    const participants = within(dialog).getByRole("combobox", { name: "Add agents or people" });
    fireEvent.focus(participants);
    fireEvent.change(participants, { target: { value: "research" } });
    fireEvent.click(await screen.findByRole("option", { name: /researcher/ }));
    await createIn(dialog, "design-review");

    await waitFor(() =>
      expect(client.createChat).toHaveBeenCalledWith(
        expect.objectContaining({ name: "design-review", agentIds: ["a2"], kind: "group" }),
      ),
    );
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/chats/rooms/r-new"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("opens from an agent's page with that agent already picked", async () => {
    client.createChat.mockResolvedValue(made("r-agent", "a1"));
    renderAt("/chats/agents/a1", storeWith([chat("c1", "a1")]));
    fireEvent.click(await screen.findByRole("button", { name: "New room" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByRole("button", { name: "Remove notes-helper" });
    await createIn(dialog, "with-notes");

    await waitFor(() =>
      expect(client.createChat).toHaveBeenCalledWith(
        expect.objectContaining({ name: "with-notes", agentIds: ["a1"] }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe("/chats/rooms/r-agent"),
    );
  });

  it("makes a room on a messaging app through the dashboard's rooms route, private by default", async () => {
    messaging.bridges.mockResolvedValue([
      {
        bridge_id: "b1",
        bridge_type: "slack",
        display_name: "Acme Slack",
        status: "active",
        channel_creation_supported: true,
        channel_creation_enabled: true,
        channel_ids_refused: null,
      },
    ] as never);
    messaging.myIdentities.mockResolvedValue([
      { bridge_id: "b1", external_user_id: "U1", external_username: "ada", verified: true },
    ] as never);
    const calls: { path: string; body: unknown }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      calls.push({ path, body: init?.body ? JSON.parse(String(init.body)) : null });
      const answer = path.endsWith("/rooms") ? { id: "r-slack" } : [];
      return new Response(JSON.stringify(answer), { status: 200 });
    });
    renderAt("/chats?tab=rooms", storeWith([]));
    fireEvent.click(await screen.findByText("New Room"));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(await within(dialog).findByRole("button", { name: "Messaging app: Switch" }));
    fireEvent.click(await screen.findByRole("menuitemradio", { name: "Acme Slack" }));
    await within(dialog).findByRole("radiogroup", { name: "Channel in Acme Slack" });
    expect(within(dialog).getByText("Switch can’t move a room to another channel later.")).toBeTruthy();
    await createIn(dialog, "launch");

    await waitFor(() =>
      expect(calls.find((call) => call.path === "/gateway/rooms")?.body).toEqual({
        name: "launch",
        description: "",
        instructions: null,
        bridge_id: "b1",
        channel_type: "channel_private",
        read_visibility: "private",
        write_visibility: "private",
        agent_ids: [],
      }),
    );
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/chats/rooms/r-slack"));
  });

  it("keeps what a deleted room's page left to say, until it is dismissed", async () => {
    const notice = "The room was deleted, but its Slack channel could not be archived. Archive it in Slack by hand.";
    renderAt({ pathname: "/chats", search: "?tab=rooms", state: { notice } }, storeWith([]));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain(notice);
    fireEvent.click(within(alert).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByText(notice)).toBeNull());
  });

  async function openNewRoom() {
    renderAt("/chats?tab=rooms", storeWith([]));
    fireEvent.click(await screen.findByText("New Room"));
    return screen.findByRole("dialog");
  }

  it("closes on a click outside it", async () => {
    await openNewRoom();
    clickOutsideDialog();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("closes on Escape", async () => {
    const dialog = await openNewRoom();
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("stays open to a click outside or Escape while the room is being made", async () => {
    client.createChat.mockReturnValue(new Promise(() => {}));
    const dialog = await openNewRoom();
    await createIn(dialog, "pending");
    await waitFor(() => expect(client.createChat).toHaveBeenCalled());
    clickOutsideDialog();
    fireEvent.keyDown(dialog, { key: "Escape" });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.getByRole("dialog")).toBe(dialog);
  });

  it("opens where the old New room page now leads, and leaves no trace of it in the address", async () => {
    renderAt("/chats?tab=rooms&new=room", storeWith([]));
    expect(within(await screen.findByRole("dialog")).getByText("New room")).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/chats?tab=rooms"));
  });
});

describe("switch-buddy not set up yet, in Chats → Agents", () => {
  const BUDDY_SETUP = { hosted_agents: true, agent_management: true };
  const buddy = {
    id: "m-buddy",
    agent_id: "b1",
    name: "switch-buddy-ada",
    template: null,
    controller_id: "c1",
    updated_at: "2026-01-01T00:00:00Z",
    definition: { provider: "claude-code" },
  } as unknown as ManagedAgent;
  const others = () => [agent("a3", "someone-elses", "u2")];

  beforeEach(() => {
    features.value = { ...BUDDY_SETUP };
  });

  function agentRows(): string[] {
    return within(screen.getByLabelText("Your agents"))
      .getAllByTitle(/./)
      .map((row) => row.getAttribute("title") ?? "");
  }

  it("is listed, and open, when the person has no agent at all: never 'No agents yet'", async () => {
    agents.listEntries.mockResolvedValue(others());
    renderAt("/chats", storeWith([]));
    await screen.findByTitle("switch-buddy-ada");
    expect(agentRows()).toEqual(["switch-buddy-ada"]);
    expect(within(screen.getByLabelText("Your agents")).getByText("Not set up")).toBeTruthy();
    expect(screen.queryByText("No agents yet.")).toBeNull();
    expect(screen.queryByText("No agents to chat with yet.")).toBeNull();
    expect(screen.queryByText("Go to Agents")).toBeNull();
    const pane = screen.getByLabelText("switch-buddy-ada, not set up yet");
    expect(within(pane).getByText(/your assistant for everything in Switch/)).toBeTruthy();
    expect(within(pane).getByRole("link", { name: "Set up switch-buddy" }).getAttribute("href")).toBe(
      "/get-started?from=pending",
    );
    expect(screen.getByTestId("where").textContent).toBe("/chats");
  });

  it("is listed first beside the person's agents, and opens its pane with one-click start", async () => {
    ready.value = { state: "ready", provider: { id: "claude-code", label: "Claude Code" } };
    renderAt("/chats", storeWith([chat("c1", "a1", { lastMessage: sent(1, "01") })]));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/a1"));
    await screen.findByTitle("switch-buddy-ada");
    expect(agentRows()).toEqual(["switch-buddy-ada", "notes-helper", "researcher"]);

    fireEvent.click(screen.getByTitle("switch-buddy-ada"));
    expect(screen.getByTestId("where").textContent).toBe("/chats?buddy=setup");
    const pane = screen.getByLabelText("switch-buddy-ada, not set up yet");
    expect(within(pane).getByText(/Claude Code is already signed in/)).toBeTruthy();
    expect(
      within(pane).getByRole("link", { name: "Start switch-buddy with Claude Code" }).getAttribute("href"),
    ).toBe("/get-started?from=pending&start=claude-code");
    expect(screen.queryByTestId("chat-panel")).toBeNull();
  });

  it("is not listed once the person has a buddy: the real one is", async () => {
    vi.mocked(managementClient.managedAgents).mockResolvedValue([buddy]);
    agents.listEntries.mockResolvedValue([agent("b1", "switch-buddy-ada", "me")]);
    renderAt("/chats", storeWith([]));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/b1"));
    expect(agentRows()).toEqual(["switch-buddy-ada"]);
    expect(screen.queryByText("Not set up")).toBeNull();
    expect(screen.queryByLabelText("switch-buddy-ada, not set up yet")).toBeNull();
  });

  it("is not listed where Switch does not offer buddy setup: the empty states stay", async () => {
    features.value = { agent_management: true };
    agents.listEntries.mockResolvedValue(others());
    renderAt("/chats", storeWith([]));
    expect(await screen.findByText("No agents yet.")).toBeTruthy();
    expect(screen.getByText("No agents to chat with yet.")).toBeTruthy();
    expect(screen.queryByText("Not set up")).toBeNull();
    expect(managementClient.managedAgents).not.toHaveBeenCalled();
  });

  it("is not listed when the person's agents cannot be read", async () => {
    vi.mocked(managementClient.managedAgents).mockRejectedValue(new Error("Switch did not answer."));
    agents.listEntries.mockResolvedValue(others());
    renderAt("/chats", storeWith([]));
    expect(await screen.findByText("No agents to chat with yet.")).toBeTruthy();
    expect(screen.queryByText("Not set up")).toBeNull();
  });

  it("does not first say the list is empty while the person's agents are read", async () => {
    vi.mocked(managementClient.managedAgents).mockReturnValue(new Promise(() => {}));
    agents.listEntries.mockResolvedValue(others());
    renderAt("/chats", storeWith([]));
    await waitFor(() => expect(agents.listEntries).toHaveBeenCalled());
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
    expect(screen.getByLabelText("Your agents")).toBeTruthy();
    expect(screen.queryByText("No agents yet.")).toBeNull();
    expect(screen.queryByText("No agents to chat with yet.")).toBeNull();
  });

  it("is replaced by the real buddy, without a reload, once the agents listed change", async () => {
    agents.listEntries.mockResolvedValue(others());
    renderAt("/chats?buddy=setup", storeWith([]));
    await screen.findByLabelText("switch-buddy-ada, not set up yet");

    // The buddy is made elsewhere (Get started): the next read of the agents lists it.
    vi.mocked(managementClient.managedAgents).mockResolvedValue([buddy]);
    agents.listEntries.mockResolvedValue([...others(), agent("b1", "switch-buddy-ada", "me")]);
    await act(() => queryClient.invalidateQueries({ queryKey: ["chat-agents"] }));

    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/b1"));
    expect(screen.queryByText("Not set up")).toBeNull();
    expect(agentRows()).toEqual(["switch-buddy-ada"]);
    expect(screen.getByRole("heading", { name: "switch-buddy-ada" })).toBeTruthy();
  });

  it("lists an agent a new chat names, so the buddy's Welcome chat brings it in", async () => {
    agents.listEntries.mockResolvedValue(others());
    const store = storeWith([]);
    renderAt("/chats", store);
    await screen.findByLabelText("switch-buddy-ada, not set up yet");
    const reads = agents.listEntries.mock.calls.length;

    vi.mocked(managementClient.managedAgents).mockResolvedValue([buddy]);
    agents.listEntries.mockResolvedValue([...others(), agent("b1", "switch-buddy-ada", "me")]);
    act(() => store.add(WEB_SERVER_ID, chat("welcome", "b1", { lastMessage: sent(1, "01") })));

    await waitFor(() => expect(agents.listEntries.mock.calls.length).toBeGreaterThan(reads));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/chats/agents/b1"));
    expect(screen.queryByText("Not set up")).toBeNull();
  });

  it("reads the person's agents again on coming back to the tab", async () => {
    agents.listEntries.mockResolvedValue(others());
    renderAt("/chats", storeWith([]));
    await screen.findByLabelText("switch-buddy-ada, not set up yet");
    const reads = vi.mocked(managementClient.managedAgents).mock.calls.length;

    vi.mocked(managementClient.managedAgents).mockResolvedValue([buddy]);
    agents.listEntries.mockResolvedValue([agent("b1", "switch-buddy-ada", "me")]);
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(vi.mocked(managementClient.managedAgents).mock.calls.length).toBeGreaterThan(reads));
    await waitFor(() => expect(screen.queryByText("Not set up")).toBeNull());
    focusManager.setFocused(undefined);
  });
});
