import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DirectoryPerson, LinkCode } from "@switch-console/switch-client/contracts/messaging";
import { bridgeDetail, pendingIdentity } from "../collaborations/testFixtures";
import AccountSearch from "./AccountSearch";
import { messagingClient } from "../../data/clients";
import type { DirectorySearch } from "@switch-console/switch-client/contracts/messaging";

vi.mock("../../data/clients", () => ({ messagingClient: { searchBridgeDirectory: vi.fn(), claimBridgeIdentity: vi.fn(), myIdentities: vi.fn(), myPendingIdentities: vi.fn() } }));



const app = bridgeDetail({ bridge_id: "b1", display_name: "Acme Slack" });

const person = (overrides: Partial<DirectoryPerson> = {}): DirectoryPerson => ({
  external_user_id: "U-ada",
  username: "ada",
  display_name: "Ada Lovelace",
  email: "ada@example.com",
  has_handle: true,
  known_external_user_id: null,
  claimed_by: [],
  ...overrides,
});

const code: LinkCode = {
  code: "ABCD-EFGH",
  expires_at: "2026-11-10T12:30:00Z",
  expires_in_seconds: 1800,
  instructions: "Post `!link-account ABCD-EFGH` from that account.",
};

function search(props: Partial<Parameters<typeof AccountSearch>[0]> = {}) {
  const handlers = { onBusy: vi.fn(), onAnnounce: vi.fn(), onLinked: vi.fn(), onConfirm: vi.fn() };
  render(<AccountSearch app={app} currentUserId="u-ada" {...handlers} {...props} />);
  return handlers;
}

const type = (text: string) =>
  fireEvent.change(screen.getByLabelText("Search Acme Slack"), { target: { value: text } });

describe("AccountSearch", () => {
  beforeEach(() => {
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([]);
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("waits for two characters before asking the platform", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({ source: "directory", note: null, users: [] });
    search();
    type("a");
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(messagingClient.searchBridgeDirectory).not.toHaveBeenCalled();

    type("ad");
    await waitFor(() => expect(messagingClient.searchBridgeDirectory).toHaveBeenCalledWith("b1", "ad"));
    expect(await screen.findByText("Nobody in Acme Slack matches “ad”.")).toBeTruthy();
  });

  it("links the account picked, and waits on the code the claim returned", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({
      source: "directory",
      note: null,
      users: [person()],
    });
    vi.mocked(messagingClient.claimBridgeIdentity).mockResolvedValue({
      id: "acct-1",
      bridge_id: "b1",
      external_user_id: "U-ada",
      external_username: "ada",
      claimed_by: [],
      link_request: { user_id: "u-ada", code },
    });
    const { onConfirm } = search();
    type("ada");

    const thisIsMe = await screen.findByRole("button", { name: "This is me: Ada Lovelace, @ada" });
    await act(async () => fireEvent.click(thisIsMe));

    expect(messagingClient.claimBridgeIdentity).toHaveBeenCalledWith("b1", person());
    expect(onConfirm).toHaveBeenCalledWith(
      { identityId: "acct-1", username: "ada", kind: "pending" },
      code,
    );
  });

  it("is done at once when the claim comes back already confirmed", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({ source: "directory", note: null, users: [person()] });
    vi.mocked(messagingClient.claimBridgeIdentity).mockResolvedValue({
      id: "acct-1",
      bridge_id: "b1",
      external_user_id: "U-ada",
      external_username: "ada",
      claimed_by: [{ user_id: "u-ada", user_name: "ada", verified: true, can_unlink: true }],
      link_request: null,
    });
    const { onLinked, onConfirm } = search();
    type("ada");

    const thisIsMe = await screen.findByRole("button", { name: "This is me: Ada Lovelace, @ada" });
    await act(async () => fireEvent.click(thisIsMe));

    expect(onLinked).toHaveBeenCalledWith("ada", "U-ada");
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("says who else is linked, and what is already yours", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({
      source: "directory",
      note: null,
      users: [
        person({
          claimed_by: [{ user_id: "u-bob", user_name: "bob", verified: true, can_unlink: false }],
        }),
        person({
          external_user_id: "U-ada2",
          username: "ada.two",
          known_external_user_id: "acct-2",
          claimed_by: [{ user_id: "u-ada", user_name: "ada", verified: false, can_unlink: true }],
        }),
      ],
    });
    const { onConfirm } = search();
    type("ada");

    expect(await screen.findByText("Also linked to bob")).toBeTruthy();
    expect(screen.getByText("Linked, not confirmed")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Confirm @ada.two" }));
    expect(onConfirm).toHaveBeenCalledWith(
      { identityId: "acct-2", username: "ada.two", kind: "unverified" },
      null,
    );
  });

  it("offers to finish a link already waiting rather than linking again", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({ source: "directory", note: null, users: [person()] });
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([
      pendingIdentity({ id: "acct-1", bridge_id: "b1", external_user_id: "U-ada" }),
    ]);
    const { onConfirm } = search();
    await waitFor(() => expect(messagingClient.myPendingIdentities).toHaveBeenCalled());
    type("ada");

    fireEvent.click(await screen.findByRole("button", { name: "Finish linking @ada" }));
    expect(onConfirm).toHaveBeenCalledWith({ identityId: "acct-1", username: "ada", kind: "pending" }, null);
    expect(messagingClient.claimBridgeIdentity).not.toHaveBeenCalled();
  });

  it("offers only what the search can match, as the connection says", () => {
    search({ app: { ...app, directory_search_hint: "Your name or handle" } });

    expect(screen.getByLabelText("Search Acme Slack").getAttribute("placeholder")).toBe("Your name or handle");
  });

  it("names someone without a handle by their name, with no made-up @handle", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({
      source: "known",
      note: "Telegram has no user directory.",
      users: [person({ external_user_id: "42", username: "MM_42", display_name: "M M", email: null, has_handle: false })],
    });
    search({ app: { ...app, directory_search_supported: false } });
    type("M M");

    expect(await screen.findByRole("button", { name: "This is me: M M" })).toBeTruthy();
    expect(screen.getByText("M M")).toBeTruthy();
    expect(screen.queryByText(/@MM_42/)).toBeNull();
  });

  it("hands the confirmation their name, so it doesn't show the made-up handle either", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({
      source: "known",
      note: null,
      users: [person({ external_user_id: "42", username: "MM_42", display_name: "M M", email: null, has_handle: false })],
    });
    vi.mocked(messagingClient.claimBridgeIdentity).mockResolvedValue({
      id: "acct-42",
      bridge_id: "b1",
      external_user_id: "42",
      external_username: "MM_42",
      claimed_by: [],
      link_request: { user_id: "u-ada", code },
    });
    const { onConfirm } = search({ app: { ...app, directory_search_supported: false } });
    type("M M");
    fireEvent.click(await screen.findByRole("button", { name: "This is me: M M" }));

    await waitFor(() =>
      expect(onConfirm).toHaveBeenCalledWith(
        { identityId: "acct-42", username: "MM_42", displayName: "M M", kind: "pending" },
        code,
      ),
    );
  });

  it("captions a list drawn from the accounts Switch has seen", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({
      source: "known",
      note: "Telegram has no user directory.",
      users: [],
    });
    search({ app: { ...app, directory_search_supported: false } });

    expect(screen.getByText(/It has no directory, so you appear here once you have sent a message/)).toBeTruthy();
    type("ada");
    expect(await screen.findByText("Telegram has no user directory.")).toBeTruthy();
    expect(screen.getByText("Nobody Switch has seen in Acme Slack matches “ada”.")).toBeTruthy();
  });

  it("shows Switch's reason when a search is refused", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockRejectedValueOnce(
      new Error("Slack is answering too many searches. Try again in 30 seconds."),
    );
    search();
    type("ada");

    expect(await screen.findByText("Slack is answering too many searches. Try again in 30 seconds.")).toBeTruthy();
  });

  it("reads which links are waiting each time the search opens, not from before", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({ source: "directory", note: null, users: [person()] });
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([
      pendingIdentity({ id: "acct-1", bridge_id: "b1", external_user_id: "U-ada" }),
    ]);
    search();
    type("ada");
    expect(await screen.findByRole("button", { name: "Finish linking @ada" })).toBeTruthy();
    cleanup();

    // The link was cancelled while its code was up; the search opened again
    // after that offers to link, not the dead code.
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    search();
    type("ada");
    expect(await screen.findByRole("button", { name: "This is me: Ada Lovelace, @ada" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Finish linking @ada" })).toBeNull();
  });

  it("shows Switch's reason when a claim is refused, and lets another be tried", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({ source: "directory", note: null, users: [person()] });
    vi.mocked(messagingClient.claimBridgeIdentity).mockRejectedValue(
      new Error("This account cannot be linked to anyone. It is a bot."),
    );
    const { onBusy, onConfirm } = search();
    type("ada");

    const thisIsMe = await screen.findByRole("button", { name: "This is me: Ada Lovelace, @ada" });
    await act(async () => fireEvent.click(thisIsMe));

    expect(screen.getByText("This account cannot be linked to anyone. It is a bot.")).toBeTruthy();
    expect(onConfirm).not.toHaveBeenCalled();
    expect(onBusy.mock.calls).toEqual([[true], [false]]);
    expect((thisIsMe as HTMLButtonElement).disabled).toBe(false);
  });

  it("tells the dialog's live region how many people a search found", async () => {
    vi.mocked(messagingClient.searchBridgeDirectory).mockResolvedValue({ source: "directory", note: null, users: [person()] });
    const { onAnnounce } = search();
    type("ada");

    await waitFor(() => expect(onAnnounce).toHaveBeenLastCalledWith("1 person found."));
  });

  it("drops a search that comes back after the query got too short", async () => {
    let answer: (value: DirectorySearch) => void = () => {};
    vi.mocked(messagingClient.searchBridgeDirectory).mockImplementation(
      () => new Promise((resolve) => (answer = resolve)),
    );
    search();
    type("ada");
    await waitFor(() => expect(messagingClient.searchBridgeDirectory).toHaveBeenCalled());

    type("a");
    await act(async () => answer({ source: "directory", note: null, users: [person()] }));

    expect(screen.queryByText("Ada Lovelace")).toBeNull();
    expect(screen.getByText(/Type at least 2 characters/)).toBeTruthy();
  });
});
