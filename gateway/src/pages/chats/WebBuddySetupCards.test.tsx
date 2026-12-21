import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { STARTING_REREAD_GAP_MS, STARTING_REREADS } from "@switch-console/chat-ui/model/device-link";
import type { ChatsStore } from "@switch-console/switch-client/stores/chats-store";
import { withChatHost } from "@switch-console/chat-ui/testing";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { platformLabel } from "../../theme/format";
import { GatewayRequestError } from "@switch-console/switch-client/client/browser-gateway";
import { WEB_BUDDY_STAY_MESSAGE, WebBuddySetupCards } from "./WebBuddySetupCards";

const auth = vi.hoisted(() => ({ canAdminTenant: true }));
vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "me", name: "Ada Lovelace" },
    session: { tenant: { id: "t1" } },
    canAdminTenant: auth.canAdminTenant,
  }),
}));

const messaging = vi.hoisted(() => ({
  bridges: vi.fn(),
  myIdentities: vi.fn(),
}));
const rooms = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("../../data/clients", () => ({ messagingClient: messaging, roomsClient: rooms }));

const client = vi.hoisted(() => ({ createChat: vi.fn() }));
vi.mock("./webChatClient", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./webChatClient")>()),
  webChatsClient: client,
}));

// The dashboard's own connect and link screens, tested where they live.
vi.mock("../collaborations/RegisterMessagingAppDialog", () => ({
  ConnectMessagingAppContent: ({ platform, onLeftStarting }: { platform: string; onLeftStarting: () => void }) => (
    <div>
      <p>Connect {platform}</p>
      <button onClick={onLeftStarting}>Leave while the connection starts</button>
    </div>
  ),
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
  messaging.bridges.mockResolvedValue([]);
  messaging.myIdentities.mockResolvedValue([]);
  client.createChat.mockRejectedValue(
    new GatewayRequestError("http", "No such operation", 404, "NO_SUCH_OPERATION"),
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

  it("reads the apps again for about a minute when the connect screen goes while a linked phone's connection starts", async () => {
    renderCards();
    fireEvent.click(await screen.findByRole("button", { name: /Slack/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Connect Slack" }));
    await screen.findByRole("dialog");
    await waitFor(() => expect(messaging.bridges).toHaveBeenCalled());
    const before = messaging.bridges.mock.calls.length;
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      fireEvent.click(screen.getByRole("button", { name: "Leave while the connection starts" }));
      await act(async () => vi.advanceTimersByTime(STARTING_REREAD_GAP_MS * STARTING_REREADS));

      expect(messaging.bridges).toHaveBeenCalledTimes(before + STARTING_REREADS);
    } finally {
      vi.useRealTimers();
    }
  });

  it("asks to link an account on a connected app, inside the walk-through", async () => {
    messaging.bridges.mockResolvedValue([slack()]);
    renderCards();
    fireEvent.click(await screen.findByRole("button", { name: "Link account" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain("Link your Slack account");
    expect(dialog.textContent).toContain("Link on Acme Slack");
  });

  it("makes the private channel once the app is connected and the account linked", async () => {
    messaging.bridges.mockResolvedValue([slack()]);
    messaging.myIdentities.mockResolvedValue([{ bridge_id: "b1", external_user_id: "U1" }]);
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
    messaging.bridges.mockResolvedValue([teams(null)]);
    messaging.myIdentities.mockResolvedValue([{ bridge_id: "b3", external_user_id: "aad-1" }]);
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
    messaging.bridges.mockResolvedValue([teams(NO_TEAM)]);
    messaging.myIdentities.mockResolvedValue([{ bridge_id: "b3", external_user_id: "aad-1" }]);
    renderCards();
    expect(await screen.findByText("Continue in Microsoft Teams")).toBeTruthy();
    expect(screen.getByText("!invite-agent @switch-buddy-ada")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Open chat and continue/ })).toBeNull();
  });

  it("opens the walk-through on the channel step coming back from linking in the app", async () => {
    messaging.bridges.mockResolvedValue([slack()]);
    messaging.myIdentities.mockResolvedValue([{ bridge_id: "b1", external_user_id: "U1" }]);
    renderCards("/chats/agents/a1?chat=r1&linked=b1");
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(dialog.textContent).toContain("Continue in a private Slack channel"));
    expect(screen.getByTestId("address").textContent).toBe("/chats/agents/a1?chat=r1");
  });

  it("leaves the walk-through closed without the mark of a link just made", async () => {
    messaging.bridges.mockResolvedValue([slack()]);
    messaging.myIdentities.mockResolvedValue([{ bridge_id: "b1", external_user_id: "U1" }]);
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
    messaging.bridges.mockResolvedValue([discord()]);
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
    messaging.bridges.mockResolvedValue([discord()]);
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
    messaging.bridges.mockResolvedValue([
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
    messaging.bridges.mockRejectedValue(new Error("down"));
    renderCards();
    expect(await screen.findByText("Couldn’t check your messaging apps")).toBeTruthy();
    expect(screen.queryByText(/No messaging app is connected/)).toBeNull();
  });

  it("lets an admin put Switch in a team from the Teams step", async () => {
    messaging.bridges.mockResolvedValue([teams(NO_TEAM)]);
    messaging.myIdentities.mockResolvedValue([{ bridge_id: "b3", external_user_id: "aad-1" }]);
    renderCards();

    expect(await screen.findByText(NO_TEAM)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Manage Microsoft Teams…" }));

    expect(await screen.findByText("Managing Microsoft Teams on Acme Teams")).toBeTruthy();
  });

  it("tells a member on the Teams step to ask an admin", async () => {
    auth.canAdminTenant = false;
    messaging.bridges.mockResolvedValue([teams(NO_TEAM)]);
    messaging.myIdentities.mockResolvedValue([{ bridge_id: "b3", external_user_id: "aad-1" }]);
    renderCards();

    expect(await screen.findByText(NO_TEAM)).toBeTruthy();
    expect(screen.getByText("Ask a workspace admin to add Switch to a team.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Manage Microsoft Teams…" })).toBeNull();
  });
});
