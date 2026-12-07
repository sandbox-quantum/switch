import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ChatsStore } from "@switch-console/chat-ui/stores/chats-store";
import { withChatHost } from "@switch-console/chat-ui/testing";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatRequestError } from "./webChatClient";
import { WEB_BUDDY_STAY_MESSAGE, WebBuddySetupCards } from "./WebBuddySetupCards";

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "me", name: "Ada Lovelace" },
    session: { tenant: { id: "t1" } },
  }),
}));

const api = vi.hoisted(() => ({
  fetchBridges: vi.fn(),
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
      <QueryClientProvider client={new QueryClient()}>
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
      { chats, bridgePlatformLabel: (type) => (type === "slack" ? "Slack" : (type ?? "")) },
    ),
  );
}

beforeEach(() => {
  api.fetchBridges.mockResolvedValue([]);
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
    fireEvent.click(screen.getByRole("button", { name: /Slack/ }));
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
});
