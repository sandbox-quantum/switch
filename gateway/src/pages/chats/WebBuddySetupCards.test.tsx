import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ChatsStore } from "@switch-console/chat-ui/stores/chats-store";
import { withChatHost } from "@switch-console/chat-ui/testing";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { platformLabel } from "../../theme/format";
import { ChatRequestError } from "./webChatClient";
import { WEB_BUDDY_STAY_MESSAGE, WebBuddySetupCards } from "./WebBuddySetupCards";

const auth = vi.hoisted(() => ({ canAdminTenant: true }));
vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "me", name: "Ada Lovelace" },
    session: { tenant: { id: "t1" } },
    canAdminTenant: auth.canAdminTenant,
  }),
}));

const api = vi.hoisted(() => ({
  fetchBridges: vi.fn(),
  fetchBridgeTypes: vi.fn(),
  fetchMyIdentities: vi.fn(),
  fetchRoom: vi.fn(),
}));
vi.mock("../../data/api", () => api);

const client = vi.hoisted(() => ({ createChat: vi.fn() }));
vi.mock("./webChatClient", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./webChatClient")>()),
  webChatsClient: client,
}));

// The dashboard's own connect and link screens, tested where they live.
vi.mock("../collaborations/RegisterMessagingAppDialog", () => ({
  ConnectMessagingAppContent: ({ platform }: { platform: string }) => <p>Connect {platform}</p>,
}));
vi.mock("../collaborations/TeamsPlacementDialog", () => ({
  default: ({ bridge }: { bridge: { display_name: string } | null }) =>
    bridge ? <p>Managing Microsoft Teams on {bridge.display_name}</p> : null,
}));
vi.mock("../messaging-apps/LinkAccountDialog", () => ({
  LinkAccountPanel: ({ open }: { open: { app: { display_name: string } } }) => (
    <p>Link on {open.app.display_name}</p>
  ),
}));

const timeline = { messages: [] as never[], pending: [] as never[], send: vi.fn() };

function slack(status = "active") {
  return {
    bridge_id: "b1",
    bridge_type: "slack",
    display_name: "Acme Slack",
    status,
    directory_search_supported: true,
  };
}

function discord() {
  return {
    bridge_id: "b2",
    bridge_type: "discord",
    display_name: "Acme Discord",
    status: "active",
    directory_search_supported: true,
  };
}

const NO_TEAM = "No default team is set for this Teams messaging app.";

/** A Teams connection; `blocker` is why it cannot make a channel yet (no default team), or null. */
function teams(blocker: string | null) {
  return {
    bridge_id: "b3",
    bridge_type: "teams",
    display_name: "Acme Teams",
    status: "active",
    directory_search_supported: true,
    team_placement_supported: true,
    channel_creation_blocker: blocker,
  };
}

/** A Google Chat connection with no person's sign-in: Switch makes no space on it. */
function googleChat() {
  return {
    bridge_id: "b4",
    bridge_type: "google_chat",
    display_name: "Acme Google Chat",
    status: "active",
    directory_search_supported: true,
    team_placement_supported: false,
    channel_creation_blocker: "Creating a space needs a person signed in on this connection.",
  };
}

/** What a server with the flag for more platforms on lists, Google Chat among them. */
const WITH_GOOGLE_CHAT = [{ key: "slack" }, { key: "google_chat" }, { key: "whatsapp" }, { key: "zulip" }];

/** The tiles on each row of the cards, by name, staying here included. */
function tileRows(): string[][] {
  const cards = screen.getByTestId("buddy-setup-cards");
  return [...cards.querySelectorAll(".grid")].map((grid) =>
    [...grid.querySelectorAll(":scope > button")].map(
      (tile) => tile.querySelector(".font-semibold")?.textContent ?? "",
    ),
  );
}

function Address() {
  const location = useLocation();
  return <output data-testid="address">{location.pathname + location.search}</output>;
}

function renderCards(address = "/chats/agents/a1?chat=r1") {
  const chats = {
    userId: "me",
    timelines: { get: () => timeline },
    add: vi.fn(),
  } as unknown as ChatsStore;
  return render(
    withChatHost(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={[address]}>
          <Address />
          <WebBuddySetupCards
            serverId="web"
            roomId="r1"
            agentId="a1"
            agentName="switch-buddy-ada"
          />
        </MemoryRouter>
      </QueryClientProvider>,
      { chats, bridgePlatformLabel: (type) => (type ? platformLabel(type) : "messaging app") },
    ),
  );
}

beforeEach(() => {
  auth.canAdminTenant = true;
  api.fetchBridges.mockResolvedValue([]);
  // A server with the flag for more platforms off lists none of them.
  api.fetchBridgeTypes.mockResolvedValue([{ key: "slack" }, { key: "teams" }, { key: "telegram" }]);
  api.fetchMyIdentities.mockResolvedValue([]);
  client.createChat.mockRejectedValue(
    new ChatRequestError("http", "No such operation", 404, "NO_SUCH_OPERATION"),
  );
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("WebBuddySetupCards", () => {
  it("asks where the team chats, and opens the walk-through on the dashboard's connect screen", async () => {
    renderCards();
    expect(await screen.findByText("Where does your team chat?")).toBeTruthy();
    fireEvent.click(await screen.findByRole("button", { name: /Slack/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Connect Slack" }));
    expect((await screen.findByRole("dialog")).textContent).toContain("Connect slack");
  });

  it("asks to link an account on a connected app, inside the walk-through", async () => {
    api.fetchBridges.mockResolvedValue([slack()]);
    renderCards();
    fireEvent.click(await screen.findByRole("button", { name: "Link account" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain("Link your Slack account");
    expect(dialog.textContent).toContain("Link on Acme Slack");
  });

  it("makes the private channel once the app is connected and the account linked", async () => {
    api.fetchBridges.mockResolvedValue([slack()]);
    api.fetchMyIdentities.mockResolvedValue([{ bridge_id: "b1", external_user_id: "U1" }]);
    renderCards();
    const create = await screen.findByRole("button", { name: /Create channel and continue/ });
    client.createChat.mockResolvedValue({ roomId: "r2", name: "dm" });
    fireEvent.click(create);
    await waitFor(() =>
      expect(client.createChat).toHaveBeenLastCalledWith(
        expect.objectContaining({
          agentIds: ["a1"],
          bridgeId: "b1",
          requestId: "buddy-handoff:a1:b1",
          resumeOnly: false,
          announceRoomId: "r1",
        }),
      ),
    );
    const made = client.createChat.mock.lastCall![0] as { greeting: string };
    expect(made.greeting).toContain("Slack is connected");
  });

  it("opens the person's chat with the Switch app on Teams, once the account is linked", async () => {
    api.fetchBridges.mockResolvedValue([teams(null)]);
    api.fetchMyIdentities.mockResolvedValue([{ bridge_id: "b3", external_user_id: "aad-1" }]);
    renderCards();
    expect(await screen.findByText("Continue in a Microsoft Teams chat")).toBeTruthy();
    client.createChat.mockResolvedValue({ roomId: "r3", name: "switch-buddy-ada · Acme Teams" });
    fireEvent.click(screen.getByRole("button", { name: /Open chat and continue/ }));
    await waitFor(() =>
      expect(client.createChat).toHaveBeenLastCalledWith(
        expect.objectContaining({
          bridgeId: "b3",
          requestId: "buddy-handoff:a1:b3",
          resumeOnly: false,
          announceRoomId: "r1",
        }),
      ),
    );
    const made = client.createChat.mock.lastCall![0] as { greeting: string };
    expect(made.greeting).toContain("Microsoft Teams is connected and this is our chat, through the Switch app.");
    expect(made.greeting).toContain("What do you mostly work on?");
  });

  it("guides by invite on Teams while Switch is in no team there", async () => {
    api.fetchBridges.mockResolvedValue([teams(NO_TEAM)]);
    api.fetchMyIdentities.mockResolvedValue([{ bridge_id: "b3", external_user_id: "aad-1" }]);
    renderCards();
    expect(await screen.findByText("Continue in Microsoft Teams")).toBeTruthy();
    expect(screen.getByText("!invite-agent @switch-buddy-ada")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Open chat and continue/ })).toBeNull();
  });

  it("opens the walk-through on the channel step coming back from linking in the app", async () => {
    api.fetchBridges.mockResolvedValue([slack()]);
    api.fetchMyIdentities.mockResolvedValue([{ bridge_id: "b1", external_user_id: "U1" }]);
    renderCards("/chats/agents/a1?chat=r1&linked=b1");
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(dialog.textContent).toContain("Continue in a private Slack channel"));
    expect(screen.getByTestId("address").textContent).toBe("/chats/agents/a1?chat=r1");
  });

  it("leaves the walk-through closed without the mark of a link just made", async () => {
    api.fetchBridges.mockResolvedValue([slack()]);
    api.fetchMyIdentities.mockResolvedValue([{ bridge_id: "b1", external_user_id: "U1" }]);
    renderCards();
    expect(await screen.findByRole("button", { name: /Create channel and continue/ })).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("says in the chat that the person stays here", async () => {
    renderCards();
    fireEvent.click(await screen.findByRole("button", { name: /Connect an app later/ }));
    expect(timeline.send).toHaveBeenCalledWith(
      expect.objectContaining({ body: WEB_BUDDY_STAY_MESSAGE }),
    );
  });

  it("offers an admin the apps connected beside Switch, and the rest on a row to connect", async () => {
    api.fetchBridges.mockResolvedValue([discord()]);
    renderCards();
    await screen.findByText("Or connect another app");
    expect(tileRows()).toEqual([
      ["Discord", "Switch"],
      ["Slack", "Microsoft Teams", "Telegram"],
    ]);
  });

  it("offers an admin with nothing connected every app on one row", async () => {
    renderCards();
    await screen.findByText("Where does your team chat?");
    await waitFor(() =>
      expect(tileRows()).toEqual([["Slack", "Microsoft Teams", "Discord", "Telegram", "Switch"]]),
    );
    expect(screen.queryByText("Or connect another app")).toBeNull();
  });

  it("offers a member only the apps connected, and never a Connect step", async () => {
    auth.canAdminTenant = false;
    api.fetchBridges.mockResolvedValue([discord()]);
    renderCards();
    expect(await screen.findByRole("button", { name: "Link account" })).toBeTruthy();
    expect(tileRows()).toEqual([["Discord", "Switch"]]);
    expect(screen.queryByText("Or connect another app")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Connect / })).toBeNull();
    expect(screen.getByText("Use an app later")).toBeTruthy();
  });

  it("tells a member with nothing connected to ask an admin", async () => {
    auth.canAdminTenant = false;
    renderCards();
    expect(
      await screen.findByText(
        "No messaging app is connected to this workspace yet. Ask a workspace admin to connect one.",
      ),
    ).toBeTruthy();
    expect(tileRows()).toEqual([["Switch"]]);
  });

  it("tells a member with only Mattermost connected that it is, and what setup here covers", async () => {
    auth.canAdminTenant = false;
    api.fetchBridges.mockResolvedValue([
      {
        bridge_id: "b3",
        bridge_type: "mattermost",
        display_name: "Acme Mattermost",
        status: "active",
        directory_search_supported: true,
      },
    ]);
    renderCards();
    expect(
      await screen.findByText(
        "Mattermost is connected to this workspace, but switch-buddy-ada’s setup here covers Slack, Microsoft Teams, Discord and Telegram. Ask a workspace admin to connect one of those.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/No messaging app is connected/)).toBeNull();
    expect(tileRows()).toEqual([["Switch"]]);
  });

  it("never tells a member nothing is connected when the apps could not be read", async () => {
    auth.canAdminTenant = false;
    api.fetchBridges.mockRejectedValue(new Error("down"));
    renderCards();
    expect(await screen.findByText("Couldn’t check your messaging apps")).toBeTruthy();
    expect(screen.queryByText(/No messaging app is connected/)).toBeNull();
  });

  describe("Google Chat", () => {
    it("is a tile to connect only on a server that lists it, and the only one of its flagged platforms", async () => {
      api.fetchBridgeTypes.mockResolvedValue(WITH_GOOGLE_CHAT);
      renderCards();
      await waitFor(() =>
        expect(tileRows()).toEqual([["Slack", "Microsoft Teams", "Discord", "Telegram", "Google Chat", "Switch"]]),
      );
    });

    it("opens the dashboard's connect screen on it", async () => {
      api.fetchBridgeTypes.mockResolvedValue(WITH_GOOGLE_CHAT);
      renderCards();
      fireEvent.click(await screen.findByRole("button", { name: /Google Chat/ }));
      fireEvent.click(await screen.findByRole("button", { name: "Connect Google Chat" }));
      expect(await screen.findByText("Connect google_chat")).toBeTruthy();
    });

    it("is a tile once connected, even when the server's list cannot be read", async () => {
      api.fetchBridgeTypes.mockResolvedValue(null);
      api.fetchBridges.mockResolvedValue([googleChat()]);
      auth.canAdminTenant = false;
      renderCards();
      expect(await screen.findByText("Link your Google Chat account")).toBeTruthy();
      expect(tileRows()).toEqual([["Google Chat", "Switch"]]);
      expect(screen.getByText(/First open a direct chat with the Switch app in Google Chat/)).toBeTruthy();
    });

    it("guides to the direct chat with the Switch app once linked, and never makes a channel", async () => {
      api.fetchBridgeTypes.mockResolvedValue(WITH_GOOGLE_CHAT);
      api.fetchBridges.mockResolvedValue([googleChat()]);
      api.fetchMyIdentities.mockResolvedValue([{ bridge_id: "b4", external_user_id: "users/1" }]);
      renderCards();
      expect(await screen.findByText("Continue in Google Chat")).toBeTruthy();
      expect(screen.getByText(/Send this in your direct chat with the Switch app in Google Chat\./)).toBeTruthy();
      expect(screen.getByText("!invite-agent @switch-buddy-ada")).toBeTruthy();
      expect(screen.queryByRole("button", { name: /and continue/ })).toBeNull();
      expect(client.createChat).not.toHaveBeenCalled();
    });
  });

  it("lets an admin put Switch in a team from the Teams step", async () => {
    api.fetchBridges.mockResolvedValue([teams(NO_TEAM)]);
    api.fetchMyIdentities.mockResolvedValue([{ bridge_id: "b3", external_user_id: "aad-1" }]);
    renderCards();

    expect(await screen.findByText(NO_TEAM)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Manage Microsoft Teams…" }));

    expect(await screen.findByText("Managing Microsoft Teams on Acme Teams")).toBeTruthy();
  });

  it("tells a member on the Teams step to ask an admin", async () => {
    auth.canAdminTenant = false;
    api.fetchBridges.mockResolvedValue([teams(NO_TEAM)]);
    api.fetchMyIdentities.mockResolvedValue([{ bridge_id: "b3", external_user_id: "aad-1" }]);
    renderCards();

    expect(await screen.findByText(NO_TEAM)).toBeTruthy();
    expect(screen.getByText("Ask a workspace admin to add Switch to a team.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Manage Microsoft Teams…" })).toBeNull();
  });
});
