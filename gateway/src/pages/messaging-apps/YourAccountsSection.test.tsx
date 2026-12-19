import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../data/gatewayCall";
import type {
  BridgeDetail,
  LinkedIdentity,
  PendingIdentity,
} from "@switch-console/switch-client/contracts/messaging";
import { bridgeDetail, linkedIdentity, pendingIdentity } from "../collaborations/testFixtures";
import type { MyAccounts } from "./useMyAccounts";
import { rememberLinkStart, takeLinkStart } from "./linkReturn";
import YourAccountsSection, { type LinkOffer } from "./YourAccountsSection";
import { messagingClient } from "../../data/clients";

vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "u-ada", name: "Ada Lovelace", email: "ada@example.com", is_operator: false },
    capabilities: { features: {} },
  }),
}));
vi.mock("../../data/hooks", () => ({
  useBridgeTypes: () => ({ data: [], loading: false, error: null, refetch: () => {} }),
}));
vi.mock("../../data/clients", () => ({ messagingClient: { cancelLinkRequest: vi.fn(), releaseBridgeIdentity: vi.fn(), issueLinkCode: vi.fn(), myIdentities: vi.fn(), myPendingIdentities: vi.fn(), searchBridgeDirectory: vi.fn() } }));



function accounts(linked: LinkedIdentity[] | null, pending: PendingIdentity[] | null): MyAccounts {
  return { linked, pending, linkedReadAt: 1, pendingReadAt: 1, linkedAskedAt: 1, error: null, refresh: vi.fn() };
}

function section(
  apps: BridgeDetail[] | null,
  mine: MyAccounts,
  showHeading = true,
  standsHere = true,
  linkOffer: LinkOffer | null = null,
  onLinkOfferSettled = vi.fn(),
) {
  const element = (accountsNow: MyAccounts) => (
    <YourAccountsSection
      apps={apps}
      appsFailed={false}
      accounts={accountsNow}
      logos={new Map()}
      currentUserId="u-ada"
      standsHere={standsHere}
      showHeading={showHeading}
      linkOffer={linkOffer}
      onLinkOfferSettled={onLinkOfferSettled}
    />
  );
  const { rerender } = render(element(mine));
  return { rerenderWith: (accountsNow: MyAccounts) => rerender(element(accountsNow)) };
}

const slack = bridgeDetail({ bridge_id: "b1", bridge_type: "slack", display_name: "Acme Slack" });

describe("YourAccountsSection", () => {
  beforeEach(() => {
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([]);
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    vi.mocked(messagingClient.cancelLinkRequest).mockResolvedValue();
    vi.mocked(messagingClient.releaseBridgeIdentity).mockResolvedValue();
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("says the account is linked on coming back from the app's link, and only once", () => {
    window.history.replaceState(null, "", "/settings/messaging-apps?linked=b1");
    section([slack], accounts([linkedIdentity({ id: "a1", external_username: "ada" })], []));

    const dialog = screen.getByRole("dialog", { name: "Your Slack account is linked" });
    expect(within(dialog).getByTestId("link-succeeded").textContent).toContain(
      "Linked @ada to your Switch account.",
    );
    expect(window.location.search).toBe("");
  });

  it("goes back to where linking started, coming back from the app's link", () => {
    localStorage.setItem(
      "switch.link-started-from.b1",
      JSON.stringify({ path: "/chats/agents/a1?chat=r1#end", at: Date.now() }),
    );
    const replace = vi.fn();
    vi.stubGlobal("location", { ...window.location, pathname: "/settings/messaging-apps", search: "?linked=b1", replace });
    try {
      section([slack], accounts([linkedIdentity({ id: "a1", external_username: "ada" })], []));
      expect(replace).toHaveBeenCalledWith("/chats/agents/a1?chat=r1&linked=b1#end");
      expect(screen.queryByRole("dialog")).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("ignores stored return paths that could redirect to another site", () => {
    for (const untrusted of [
      "/\\attacker.com",
      "/\\evil.com/path",
      "/\\\\evil.example",
      "//attacker.com/path",
      "/\t/attacker.com",
      "/..//evil.example",
      "https://attacker.com/path",
      "chats",
    ]) {
      rememberLinkStart("b1", untrusted);
      expect(takeLinkStart("b1")).toBeNull();
    }

    localStorage.setItem(
      "switch.link-started-from.b1",
      JSON.stringify({ path: "/\\attacker.com", at: Date.now() }),
    );
    const replace = vi.fn();
    vi.stubGlobal("location", { ...window.location, pathname: "/settings/messaging-apps", search: "?linked=b1", replace });
    try {
      section([slack], accounts([linkedIdentity({ id: "a1", external_username: "ada" })], []));
      expect(replace).not.toHaveBeenCalled();
      expect(screen.getByRole("dialog", { name: "Your Slack account is linked" })).toBeTruthy();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("offers to link an app with no account linked", () => {
    section([slack], accounts([], []));

    expect(screen.getByText("Slack · Acme Slack")).toBeTruthy();
    expect(screen.getByText("Not linked")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Link account in Acme Slack" }));
    expect(screen.getByRole("dialog", { name: "Link your Slack account" })).toBeTruthy();
  });

  it("lists every account in an app, each with its own actions", () => {
    section(
      [slack],
      accounts(
        [
          linkedIdentity({ id: "a1", external_username: "ada", linked_at: "2026-01-14T09:00:00Z" }),
          linkedIdentity({ id: "a2", external_username: "ada.old", verified: false }),
        ],
        [pendingIdentity({ id: "a3", external_username: "ada.new", requested_by_name: "bob" })],
      ),
    );

    const lines = screen.getAllByTestId("account-line");
    expect(lines).toHaveLength(3);
    expect(within(lines[0]!).getByText(/@ada · linked/)).toBeTruthy();
    expect(within(lines[0]!).getByRole("button", { name: "Unlink @ada in Acme Slack" })).toBeTruthy();
    expect(within(lines[1]!).getByText("Not confirmed")).toBeTruthy();
    expect(within(lines[1]!).getByRole("button", { name: "Confirm @ada.old in Acme Slack" })).toBeTruthy();
    expect(within(lines[1]!).getByRole("button", { name: "Unlink @ada.old in Acme Slack" })).toBeTruthy();
    expect(within(lines[2]!).getByText("@ada.new · Waiting for confirmation · started by bob")).toBeTruthy();
    expect(within(lines[2]!).getByRole("button", { name: "Finish linking @ada.new in Acme Slack" })).toBeTruthy();
    expect(within(lines[2]!).getByRole("button", { name: "Cancel link to @ada.new in Acme Slack" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Link another account in Acme Slack" })).toBeTruthy();
  });

  it("asks before unlinking, then unlinks that account", async () => {
    const mine = accounts([linkedIdentity({ id: "a1", external_username: "ada" })], []);
    section([slack], mine);

    fireEvent.click(screen.getByRole("button", { name: "Unlink @ada in Acme Slack" }));
    const dialog = screen.getByRole("dialog", { name: "Unlink chat account" });
    expect(within(dialog).getByText(/@ada in Acme Slack will stop being recognised as you. Agents there will treat/)).toBeTruthy();
    await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Unlink" })));

    expect(messagingClient.releaseBridgeIdentity).toHaveBeenCalledWith("b1", "a1");
    expect(mine.refresh).toHaveBeenCalled();
    expect(await screen.findByText("Unlinked @ada.")).toBeTruthy();
  });

  it("cancels a waiting link without unlinking anything", async () => {
    const mine = accounts([], [pendingIdentity({ id: "a3" })]);
    section([slack], mine);

    await act(async () => fireEvent.click(screen.getByRole("button", { name: /^Cancel link to/ })));

    expect(messagingClient.cancelLinkRequest).toHaveBeenCalledWith("b1", "a3");
    // Its row goes once the list is read again; focus waits on the app's own
    // button rather than falling to the top of the page.
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Link account in Acme Slack" }));
    expect(messagingClient.releaseBridgeIdentity).not.toHaveBeenCalled();
    expect(mine.refresh).toHaveBeenCalled();
  });

  it("opens the confirmation for a waiting link straight away", async () => {
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([pendingIdentity({ id: "a3" })]);
    vi.mocked(messagingClient.issueLinkCode).mockResolvedValue({
      code: "ABCD-EFGH",
      expires_at: "2026-11-10T12:30:00Z",
      expires_in_seconds: 1800,
      instructions: "Post `!link-account ABCD-EFGH` from that account.",
    });
    section([slack], accounts([], [pendingIdentity({ id: "a3" })]));

    fireEvent.click(screen.getByRole("button", { name: /^Finish linking/ }));

    expect(screen.getByRole("dialog", { name: "Confirm your Slack account" })).toBeTruthy();
    expect(await screen.findByTestId("link-code")).toBeTruthy();
    expect(messagingClient.issueLinkCode).toHaveBeenCalledWith("b1", "a3");
  });

  it("greys out linking in an app that isn't running, and still lets an account go", () => {
    section(
      [{ ...slack, status: "error" }],
      accounts([], [pendingIdentity({ id: "a3" })]),
    );

    expect(screen.getByText("Error")).toBeTruthy();
    // Said in the row, where a keyboard can reach it.
    expect(screen.getByText(/Acme Slack isn't running, so Switch can't look accounts up/)).toBeTruthy();
    expect((screen.getByRole("button", { name: "Link account in Acme Slack" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /^Finish linking/ }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /^Cancel link to/ }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("says when there are no apps, and when the accounts could not be read", () => {
    section([], accounts([], []));
    expect(screen.getByText("No messaging apps are connected to this workspace yet.")).toBeTruthy();
    cleanup();

    section([slack], { ...accounts(null, null), error: "Failed" });
    expect(screen.getByText(/Could not load your accounts/)).toBeTruthy();
  });

  it("leaves the heading out where the list is the whole page", () => {
    section([slack], accounts([], []), false);
    expect(screen.queryByRole("heading", { name: "Your accounts" })).toBeNull();
  });

  it("says what unlinking leaves when another account in the app stays linked", () => {
    section(
      [slack],
      accounts(
        [
          linkedIdentity({ id: "a1", external_username: "ada" }),
          linkedIdentity({ id: "a2", external_username: "ada.work" }),
        ],
        [],
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "Unlink @ada in Acme Slack" }));
    expect(screen.getByText(/You stay linked there as @ada.work/)).toBeTruthy();
  });

  it("offers a waiting link's app another account only once one counts", () => {
    section([slack], accounts([], [pendingIdentity({ id: "a3" })]));
    expect(screen.getByRole("button", { name: "Link account in Acme Slack" })).toBeTruthy();
  });

  it("says when the accounts could not be refreshed, rather than looking current", () => {
    section([slack], { ...accounts([linkedIdentity({ bridge_id: "b1" })], []), error: "Bad gateway" });

    expect(screen.getByText(/@ada · linked/)).toBeTruthy();
    expect(screen.getByText(/Couldn't refresh your accounts, so this may be out of date: Bad gateway/)).toBeTruthy();
  });

  it("offers the platform operator nothing to link in a workspace they don't belong to", () => {
    section([slack], accounts([], []), true, false);

    expect(screen.getByText(/You're here as the platform operator/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Link/ })).toBeNull();
  });

  it("opens the app in its platform, for everyone", () => {
    section([{ ...slack, home_url: "https://acme.slack.com" }], accounts([], []));
    expect(screen.getByRole("link", { name: "Open Acme Slack" }).getAttribute("href")).toBe("https://acme.slack.com");
  });

  it("cancels a link confirmed from a phone since the row was read without calling it an error", async () => {
    vi.mocked(messagingClient.cancelLinkRequest).mockRejectedValue(
      new ApiError(404, "That user has no link to this account waiting to be confirmed", "That user has no link to this account waiting to be confirmed"),
    );
    const mine = accounts([], [pendingIdentity({ id: "a3" })]);
    section([slack], mine);

    await act(async () => fireEvent.click(screen.getByRole("button", { name: /^Cancel link to/ })));

    expect(screen.queryByText(/no link to this account waiting/)).toBeNull();
    expect(mine.refresh).toHaveBeenCalled();
  });

  describe("an app just added", () => {
    it("opens linking an account there by itself", () => {
      const settled = vi.fn();
      section([slack], accounts([], []), true, true, { app: slack, askedAt: 1 }, settled);

      expect(screen.getByRole("dialog", { name: "Link your Slack account" })).toBeTruthy();
      expect(settled).toHaveBeenCalledTimes(1);
    });

    it("waits for accounts read since it was added", () => {
      const settled = vi.fn();
      const { rerenderWith } = section([slack], accounts([], []), true, true, { app: slack, askedAt: 5 }, settled);

      expect(screen.queryByRole("dialog")).toBeNull();
      expect(settled).not.toHaveBeenCalled();

      rerenderWith({ ...accounts([], []), linkedAskedAt: 5, pendingReadAt: 5 });

      expect(screen.getByRole("dialog", { name: "Link your Slack account" })).toBeTruthy();
      expect(settled).toHaveBeenCalledTimes(1);
    });

    it("leaves linking closed where you already hold or await an account there", () => {
      const settled = vi.fn();
      section(
        [slack],
        accounts([], [pendingIdentity({ id: "a3", bridge_id: "b1" })]),
        true,
        true,
        { app: slack, askedAt: 1 },
        settled,
      );

      expect(screen.queryByRole("dialog")).toBeNull();
      expect(settled).toHaveBeenCalledTimes(1);
    });

    it("offers the platform operator no linking", () => {
      const settled = vi.fn();
      section([slack], accounts([], []), true, false, { app: slack, askedAt: 1 }, settled);

      expect(screen.queryByRole("dialog")).toBeNull();
      expect(settled).toHaveBeenCalledTimes(1);
    });
  });
});
