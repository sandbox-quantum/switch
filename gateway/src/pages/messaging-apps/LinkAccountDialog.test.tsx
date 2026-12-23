import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "../../data/AuthContext";
import type { LinkCode } from "@switch-console/switch-client/contracts/messaging";
import { openChannelLink } from "../../data/channelLinks";
import { ALL_OFF, AGENT_MANAGEMENT } from "../../data/featureFlags";
import * as hooks from "../../data/hooks";
import type { ManagedAgent } from "@switch-console/switch-client/contracts/management";
import { managementClient, roomsClient, messagingClient } from "../../data/clients";
import { GatewayRequestError } from "@switch-console/switch-client/client/browser-gateway";
import { webChatsClient } from "../chats/webChatClient";
import { bridgeDetail, linkedIdentity, pendingIdentity } from "../collaborations/testFixtures";
import LinkAccountDialog, { LinkAccountPanel, type LinkDialogOpen } from "./LinkAccountDialog";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));
vi.mock("../../data/hooks", () => ({ useBridgeTypes: vi.fn() }));
vi.mock("../../data/clients", () => ({
  messagingClient: { searchBridgeDirectory: vi.fn(), claimBridgeIdentity: vi.fn(), issueLinkCode: vi.fn(), cancelLinkRequest: vi.fn(), myIdentities: vi.fn(), myPendingIdentities: vi.fn() },
  managementClient: { managedAgents: vi.fn() },
  roomsClient: { get: vi.fn() },
}));
vi.mock("../../data/channelLinks", () => ({ openChannelLink: vi.fn() }));
vi.mock("../chats/webChatClient", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../chats/webChatClient")>()),
  webChatsClient: { createChat: vi.fn() },
}));



/** Signed in as Ada, on a server that manages agents (and so hands switch-buddy off to messaging apps) or not. */
function signedIn(agentManagement: boolean) {
  vi.mocked(useAuth).mockReturnValue({
    user: { id: "u-ada", name: "Ada Lovelace", email: "ada@example.com", is_operator: false },
    capabilities: {
      features: { ...ALL_OFF, [AGENT_MANAGEMENT]: agentManagement },
    },
  } as unknown as ReturnType<typeof useAuth>);
}

const BUDDY = { agent_id: "a-buddy", name: "switch-buddy-ada", template: null } as unknown as ManagedAgent;

const app = bridgeDetail({ bridge_id: "b1", bridge_type: "slack", display_name: "Acme Slack" });
const code: LinkCode = {
  code: "ABCD-EFGH",
  expires_at: "2026-11-10T12:30:00Z",
  expires_in_seconds: 1800,
  instructions: "Post `!link-account ABCD-EFGH` from that account.",
};

const onLinked = vi.fn();

function open(dialog: LinkDialogOpen) {
  const onClose = vi.fn();
  render(<LinkAccountDialog open={dialog} currentUserId="u-ada" onLinked={onLinked} onClose={onClose} />);
  return onClose;
}

describe("LinkAccountDialog", () => {
  beforeEach(() => {
    signedIn(false);
    vi.mocked(hooks.useBridgeTypes).mockReturnValue({ data: [], loading: false, error: null, refetch: vi.fn() });
    vi.mocked(managementClient.managedAgents).mockResolvedValue([BUDDY]);
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([]);
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([pendingIdentity({ id: "acct-1" })]);
    vi.mocked(messagingClient.issueLinkCode).mockResolvedValue(code);
    vi.mocked(messagingClient.cancelLinkRequest).mockResolvedValue();
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({
      source: "directory",
      note: null,
      users: [
        {
          external_user_id: "U-ada",
          username: "ada",
          display_name: "Ada Lovelace",
          email: null,
          has_handle: true,
          known_external_user_id: null,
          claimed_by: [],
        },
      ],
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("goes back to the search when a link it started is cancelled", async () => {
    vi.mocked(messagingClient.claimBridgeIdentity).mockResolvedValue({
      id: "acct-1",
      bridge_id: "b1",
      external_user_id: "U-ada",
      external_username: "ada",
      claimed_by: [],
      link_request: { user_id: "u-ada", code },
    });
    const onClose = open({ app, confirm: null });
    fireEvent.change(screen.getByLabelText("Search Acme Slack"), { target: { value: "ada" } });
    const thisIsMe = await screen.findByRole("button", { name: "This is me: Ada Lovelace, @ada" });
    await act(async () => fireEvent.click(thisIsMe));
    expect(screen.getByRole("dialog", { name: "Confirm your Slack account" })).toBeTruthy();

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Cancel link" })));

    expect(screen.getByRole("dialog", { name: "Link your Slack account" })).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("announces the number to tap in a live region that was there before it", async () => {
    vi.mocked(messagingClient.claimBridgeIdentity).mockResolvedValue({
      id: "acct-1",
      bridge_id: "b1",
      external_user_id: "U-ada",
      external_username: "ada",
      claimed_by: [],
      link_request: {
        user_id: "u-ada",
        code: { ...code, prompt: { number: 42, sent: true, unavailable_reason: null, link: null } },
      },
    });
    open({ app, confirm: null });
    const live = screen.getAllByRole("status").find((el) => el.getAttribute("aria-live") === "polite")!;
    fireEvent.change(screen.getByLabelText("Search Acme Slack"), { target: { value: "ada" } });
    await waitFor(() => expect(live.textContent).toBe("1 person found."));

    const thisIsMe = await screen.findByRole("button", { name: "This is me: Ada Lovelace, @ada" });
    await act(async () => fireEvent.click(thisIsMe));

    expect(live.isConnected).toBe(true);
    expect(live.textContent).toBe("We sent @ada a direct message on Slack. Tap 42 there.");
  });

  it("opens the direct message in the app, with the code folded away until asked for", async () => {
    vi.mocked(messagingClient.claimBridgeIdentity).mockResolvedValue({
      id: "acct-1",
      bridge_id: "b1",
      external_user_id: "U-ada",
      external_username: "ada",
      claimed_by: [],
      link_request: {
        user_id: "u-ada",
        code: {
          ...code,
          prompt: { number: 42, sent: true, unavailable_reason: null, link: "https://slack.com/app_redirect?channel=D1&team=T1" },
        },
      },
    });
    open({ app, confirm: null });
    fireEvent.change(screen.getByLabelText("Search Acme Slack"), { target: { value: "ada" } });
    const thisIsMe = await screen.findByRole("button", { name: "This is me: Ada Lovelace, @ada" });
    await act(async () => fireEvent.click(thisIsMe));

    expect(screen.getByText("We sent @ada a direct message on Slack. Tap 42 there to finish linking.")).toBeTruthy();
    expect(screen.queryByTestId("link-code")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Open Slack" }));
    expect(openChannelLink).toHaveBeenCalledWith("https://slack.com/app_redirect?channel=D1&team=T1");

    fireEvent.click(screen.getByRole("button", { name: "Didn't get the message? Use a code instead" }));
    expect(screen.getByTestId("link-code").textContent).toBe("ABCD-EFGH");
  });

  it("closes when a link opened from its row is cancelled", async () => {
    const onClose = open({ app, confirm: { identityId: "acct-1", username: "ada", kind: "pending" } });
    await screen.findByTestId("link-code");

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Cancel link" })));

    expect(onClose).toHaveBeenCalledWith(null);
  });

  it("holds Escape while a request is in flight", async () => {
    let answer: (code: LinkCode) => void = () => {};
    vi.mocked(messagingClient.issueLinkCode).mockImplementation(() => new Promise((resolve) => (answer = resolve)));
    const onClose = open({ app, confirm: { identityId: "acct-1", username: "ada", kind: "pending" } });
    await waitFor(() => expect(messagingClient.issueLinkCode).toHaveBeenCalled());

    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();

    await act(async () => answer(code));
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onClose).toHaveBeenCalledWith(null);
  });

  it("stays open saying the account is linked until Done, while the list behind it refreshes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(messagingClient.myIdentities).mockResolvedValue([linkedIdentity({ id: "acct-1" })]);
      vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
      const onClose = open({ app, confirm: { identityId: "acct-1", username: "ada", kind: "pending" } });
      const linked = { app, handle: "@ada", externalUserId: "U1", kind: "linked" };

      expect(await screen.findByText("Linked @ada to your Switch account.")).toBeTruthy();
      expect(onLinked).toHaveBeenCalledWith(linked);
      expect(screen.getByRole("heading", { name: "Your Slack account is linked" })).toBeTruthy();
      // The person confirmed in Slack, and may be back long after.
      await act(async () => vi.advanceTimersByTime(60_000));
      expect(screen.getByTestId("link-succeeded")).toBeTruthy();
      expect(onClose).not.toHaveBeenCalled();
      // Done replaces the footer's Close; the corner's stays.
      expect(screen.getAllByRole("button", { name: "Close" })).toHaveLength(1);

      fireEvent.click(screen.getByRole("button", { name: "Done" }));
      expect(onClose).toHaveBeenCalledWith(linked);
    } finally {
      vi.useRealTimers();
    }
  });

  it("reports the link when closed from the corner once linked", async () => {
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([linkedIdentity({ id: "acct-1", verified: true })]);
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    const onClose = open({ app, confirm: { identityId: "acct-1", username: "ada", kind: "unverified" } });

    expect(await screen.findByText("@ada is confirmed as yours.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledWith({ app, handle: "@ada", externalUserId: "U1", kind: "confirmed" });
  });

  describe("with a switch-buddy that can move to the app", () => {
    beforeEach(() => {
      signedIn(true);
      vi.mocked(messagingClient.myIdentities).mockResolvedValue([linkedIdentity({ id: "acct-1" })]);
      vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
      vi.mocked(roomsClient.get).mockResolvedValue({
        external_channel_url: "https://acme.slack.com/archives/C42",
      } as Awaited<ReturnType<typeof roomsClient.get>>);
      vi.mocked(webChatsClient.createChat).mockResolvedValue({ roomId: "r-42" } as Awaited<
        ReturnType<typeof webChatsClient.createChat>
      >);
    });

    it("offers chatting with it there as the only way on, and the corner still reports the link", async () => {
      const onClose = open({ app, confirm: { identityId: "acct-1", username: "ada", kind: "pending" } });

      const chat = await screen.findByRole("button", { name: "Chat with buddy on Slack" });
      expect(screen.queryByRole("button", { name: "Done" })).toBeNull();
      expect(chat).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: "Close" }));
      expect(onClose).toHaveBeenCalledWith({ app, handle: "@ada", externalUserId: "U1", kind: "linked" });
    });

    it("opens the buddy's channel in the app, made by the same hand-off as the Welcome chat's", async () => {
      open({ app, confirm: { identityId: "acct-1", username: "ada", kind: "pending" } });

      const chat = await screen.findByRole("button", { name: "Chat with buddy on Slack" });
      await act(async () => fireEvent.click(chat));

      expect(webChatsClient.createChat).toHaveBeenCalledWith(
        expect.objectContaining({ agentIds: ["a-buddy"], bridgeId: "b1", requestId: "buddy-handoff:a-buddy:b1" }),
      );
      expect(roomsClient.get).toHaveBeenCalledWith("r-42");
      expect(openChannelLink).toHaveBeenCalledWith("https://acme.slack.com/archives/C42");
    });

    it("starts again for the account just linked when the first hand-off was for another", async () => {
      vi.mocked(webChatsClient.createChat)
        .mockRejectedValueOnce(new GatewayRequestError("http", "Linked account changed.", 409, "LINKED_ACCOUNT_CHANGED"))
        .mockResolvedValue({ roomId: "r-43" } as Awaited<ReturnType<typeof webChatsClient.createChat>>);
      open({ app, confirm: { identityId: "acct-1", username: "ada", kind: "pending" } });

      const chat = await screen.findByRole("button", { name: "Chat with buddy on Slack" });
      await act(async () => fireEvent.click(chat));

      expect(vi.mocked(webChatsClient.createChat).mock.calls[1]?.[0]).toMatchObject({
        requestId: "buddy-handoff:a-buddy:b1:U1",
      });
      expect(roomsClient.get).toHaveBeenCalledWith("r-43");
    });

    it("says why when the channel can't be had, and keeps the button", async () => {
      vi.mocked(webChatsClient.createChat).mockRejectedValue(
        new GatewayRequestError("http", "You have more than one account linked here.", 409, "ACCOUNTS_AMBIGUOUS"),
      );
      open({ app, confirm: { identityId: "acct-1", username: "ada", kind: "pending" } });

      const chat = await screen.findByRole("button", { name: "Chat with buddy on Slack" });
      await act(async () => fireEvent.click(chat));

      expect(screen.getByText("You have more than one account linked here.")).toBeTruthy();
      expect(openChannelLink).not.toHaveBeenCalled();
      expect(screen.getByRole("button", { name: "Chat with buddy on Slack" })).toBeTruthy();
    });

    it("keeps Done on an app the buddy can't go to", async () => {
      open({
        app: bridgeDetail({ bridge_id: "b1", bridge_type: "telegram", display_name: "Acme Telegram" }),
        confirm: { identityId: "acct-1", username: "ada", kind: "pending" },
      });

      expect(await screen.findByRole("button", { name: "Done" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: /Chat with buddy/ })).toBeNull();
      expect(managementClient.managedAgents).not.toHaveBeenCalled();
    });

    it("offers the buddy's chat with the Switch app on Teams, opened as a chat", async () => {
      open({
        app: bridgeDetail({ bridge_id: "b1", bridge_type: "teams", display_name: "Acme Teams" }),
        confirm: { identityId: "acct-1", username: "ada", kind: "pending" },
      });

      const chat = await screen.findByRole("button", { name: "Chat with buddy on Microsoft Teams" });
      await act(async () => fireEvent.click(chat));

      expect(webChatsClient.createChat).toHaveBeenCalledWith(
        expect.objectContaining({
          bridgeId: "b1",
          requestId: "buddy-handoff:a-buddy:b1",
          greeting: expect.stringContaining("this is our chat, through the Switch app"),
        }),
      );
    });

    it("keeps Done on Teams while Switch is in no team there", async () => {
      open({
        app: bridgeDetail({
          bridge_id: "b1",
          bridge_type: "teams",
          display_name: "Acme Teams",
          channel_creation_blocker: "No default team is set for this Teams messaging app.",
        }),
        confirm: { identityId: "acct-1", username: "ada", kind: "pending" },
      });

      expect(await screen.findByRole("button", { name: "Done" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: /Chat with buddy/ })).toBeNull();
      expect(managementClient.managedAgents).not.toHaveBeenCalled();
    });

    it("keeps Done for someone with no switch-buddy", async () => {
      vi.mocked(managementClient.managedAgents).mockResolvedValue([]);
      open({ app, confirm: { identityId: "acct-1", username: "ada", kind: "pending" } });

      expect(await screen.findByRole("button", { name: "Done" })).toBeTruthy();
      await waitFor(() => expect(managementClient.managedAgents).toHaveBeenCalled());
      expect(screen.queryByRole("button", { name: /Chat with buddy/ })).toBeNull();
    });

    it("is left out where the next step is the hand-off itself", async () => {
      render(
        <LinkAccountPanel
          open={{ app, confirm: { identityId: "acct-1", username: "ada", kind: "pending" } }}
          currentUserId="u-ada"
          doneLabel="Continue"
          offerBuddy={false}
          onBusy={vi.fn()}
          onConfirming={vi.fn()}
          onLinked={vi.fn()}
          onDone={vi.fn()}
        />,
      );

      expect(await screen.findByRole("button", { name: "Continue" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: /Chat with buddy/ })).toBeNull();
    });
  });
});
