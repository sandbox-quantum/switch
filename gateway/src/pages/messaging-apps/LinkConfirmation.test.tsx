import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../data/gatewayCall";
import type { LinkCode } from "@switch-console/switch-client/contracts/messaging";
import { openChannelLink } from "../../data/channelLinks";
import { bridgeDetail, linkedIdentity, pendingIdentity } from "../collaborations/testFixtures";
import type { LinkTarget } from "./chatAccounts";
import LinkConfirmation from "./LinkConfirmation";
import { messagingClient } from "../../data/clients";
import type { LinkPrompt, LinkedIdentity } from "@switch-console/switch-client/contracts/messaging";

vi.mock("../../data/channelLinks", () => ({ openChannelLink: vi.fn() }));
vi.mock("../../data/clients", () => ({ messagingClient: { issueLinkCode: vi.fn(), cancelLinkRequest: vi.fn(), releaseBridgeIdentity: vi.fn(), myIdentities: vi.fn(), myPendingIdentities: vi.fn() } }));

const code = (overrides: Partial<LinkCode> = {}): LinkCode => ({
  code: "ABCD-EFGH",
  expires_at: "2026-11-10T12:30:00Z",
  expires_in_seconds: 1800,
  instructions: "Post `!link-account ABCD-EFGH` from that account in any channel Switch is in.",
  ...overrides,
});

/** Text on screen, leaving out the live region that repeats it for screen
 * readers. */
const SHOWN = { ignore: "[aria-live], script, style" };

const pending: LinkTarget = { identityId: "acct-1", username: "ada", kind: "pending" };
const older: LinkTarget = { identityId: "acct-1", username: "ada", kind: "unverified" };
const app = bridgeDetail({ bridge_id: "b1", display_name: "Acme Slack", bridge_type: "slack" });

function show(props: Partial<Parameters<typeof LinkConfirmation>[0]> = {}) {
  const handlers = {
    onBusy: vi.fn(),
    onAnnounce: vi.fn(),
    onConfirmed: vi.fn(),
    onCancelled: vi.fn(),
    onStartAgain: vi.fn(),
  };
  render(
    <StrictMode>
      <LinkConfirmation app={app} target={pending} initialCode={null} {...handlers} {...props} />
    </StrictMode>,
  );
  return handlers;
}

describe("LinkConfirmation", () => {
  beforeEach(() => {
    // Waiting: the link is still pending and nothing is linked yet.
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([]);
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([pendingIdentity({ id: "acct-1" })]);
    vi.mocked(messagingClient.issueLinkCode).mockResolvedValue(code());
    vi.mocked(messagingClient.cancelLinkRequest).mockResolvedValue();
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("asks for one code per opening, even when React runs the effect twice", async () => {
    show();

    expect(await screen.findByTestId("link-code")).toHaveProperty("textContent", "ABCD-EFGH");
    expect(messagingClient.issueLinkCode).toHaveBeenCalledOnce();
    expect(messagingClient.issueLinkCode).toHaveBeenCalledWith("b1", "acct-1");
  });

  it("names a person without a handle by their name, even when the bot could not message them", async () => {
    show({
      target: { identityId: "acct-1", username: "MM_42", displayName: "M M", kind: "pending" },
      initialCode: code({
        prompt: {
          number: 7,
          sent: false,
          unavailable_reason: "Telegram only lets the bot message people who have started a chat with it.",
          link: null,
        },
      } as Partial<LinkCode>),
    });

    expect(await screen.findByText(/Couldn't message M M directly/, SHOWN)).toBeTruthy();
    expect(screen.queryByText(/@MM_42/, SHOWN)).toBeNull();
  });

  it("shows the code a claim came back with, without asking for another", async () => {
    show({ initialCode: code({ code: "WXYZ-2345" }) });

    expect(screen.getByTestId("link-code").textContent).toBe("WXYZ-2345");
    await waitFor(() => expect(messagingClient.myPendingIdentities).toHaveBeenCalled());
    expect(messagingClient.issueLinkCode).not.toHaveBeenCalled();
  });

  it("shows how to post it and copies the whole command", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    show({ initialCode: code() });

    expect(screen.getByText("!link-account ABCD-EFGH")).toBeTruthy();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Copy command" })));

    expect(writeText).toHaveBeenCalledWith("!link-account ABCD-EFGH");
    expect(screen.getByRole("button", { name: "Copied" })).toBeTruthy();
  });

  it("says Linked once the account posts the code, and tells the caller at once", async () => {
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([linkedIdentity({ id: "acct-1" })]);
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    const { onConfirmed } = show({ initialCode: code() });

    expect(await screen.findByText("Linked to @ada.", SHOWN)).toBeTruthy();
    await waitFor(() => expect(onConfirmed).toHaveBeenCalledOnce());
    expect(onConfirmed).toHaveBeenCalledWith(expect.objectContaining({ id: "acct-1" }));
  });

  it("does not take an older link's absence from the pending list as a cancel", async () => {
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([
      linkedIdentity({ id: "acct-1", verified: false, awaiting_confirmation: true }),
    ]);
    const { onAnnounce } = show({ target: older, initialCode: code() });

    // Both lists read since the screen opened (it now waits on the code),
    // and still nothing called cancelled.
    await waitFor(() =>
      expect(onAnnounce).toHaveBeenLastCalledWith("Waiting for the code to be posted from @ada."),
    );
    await act(async () => {});
    expect(screen.queryByText(/was cancelled|was removed/, SHOWN)).toBeNull();
    expect(screen.getByTestId("link-code")).toBeTruthy();
  });

  it("counts an older link as confirmed once it turns confirmed", async () => {
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    vi.mocked(messagingClient.myIdentities)
      .mockResolvedValueOnce([linkedIdentity({ id: "acct-1", verified: false })])
      .mockResolvedValueOnce([linkedIdentity({ id: "acct-1", verified: false })])
      .mockResolvedValue([linkedIdentity({ id: "acct-1", verified: true })]);
    const { onConfirmed } = show({ target: older, initialCode: code() });
    expect(screen.getByTestId("link-code")).toBeTruthy();

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Get a new code" })));

    expect(await screen.findByText("@ada is confirmed.", SHOWN)).toBeTruthy();
    await waitFor(() => expect(onConfirmed).toHaveBeenCalledOnce(), { timeout: 3000 });
  });

  it("does not report a cancel when the code was posted a moment before", async () => {
    vi.mocked(messagingClient.cancelLinkRequest).mockRejectedValue(new ApiError(404, "gone", "gone"));
    const { onCancelled } = show({ initialCode: code() });
    await waitFor(() => expect(messagingClient.myIdentities).toHaveBeenCalled());
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([linkedIdentity({ id: "acct-1" })]);
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Cancel link" })));

    expect(onCancelled).not.toHaveBeenCalled();
    expect(await screen.findByText("Linked to @ada.", SHOWN)).toBeTruthy();
  });

  it("says the app is gone when it was deleted while the code was up", async () => {
    vi.mocked(messagingClient.issueLinkCode).mockRejectedValue(new ApiError(404, "Bridge not found", "Bridge not found"));
    show();

    expect(await screen.findByText("Acme Slack is no longer connected to this workspace, so this link can't be finished.", SHOWN)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Get a new code" })).toBeNull();
  });

  it("tells the dialog's live region what a screen reader should hear", async () => {
    const { onAnnounce } = show({ initialCode: code() });

    expect(onAnnounce).toHaveBeenLastCalledWith("Waiting for the code to be posted from @ada.");
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([linkedIdentity({ id: "acct-1" })]);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Get a new code" })));

    await waitFor(() => expect(onAnnounce).toHaveBeenLastCalledWith("Linked to @ada."));
  });

  it("puts focus on what the screen now says after a new code", async () => {
    show({ initialCode: code() });
    vi.mocked(messagingClient.issueLinkCode).mockResolvedValue(code({ code: "WXYZ-2345" }));

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Get a new code" })));

    await waitFor(() => expect(screen.getByTestId("link-code").textContent).toBe("WXYZ-2345"));
    expect(document.activeElement?.textContent).toBe("To finish linking @ada, post this from that account in Acme Slack.");
  });

  it("starts again with Switch's words when the link went before the screen asked", async () => {
    vi.mocked(messagingClient.issueLinkCode).mockRejectedValue(
      new ApiError(404, "You have not started linking this account. Link it first.", "You have not started linking this account. Link it first."),
    );
    const { onStartAgain } = show();

    expect(await screen.findByText("You have not started linking this account. Link it first.", SHOWN)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Start again" }));
    expect(onStartAgain).toHaveBeenCalledOnce();
  });

  it("gives Switch's reason, not a guess, when an account turns out unlinkable", async () => {
    const reason = "This account cannot be linked to anyone. It is a bot. Your earlier link to it has been removed.";
    vi.mocked(messagingClient.issueLinkCode).mockRejectedValue(new ApiError(409, reason, reason));
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([]);
    show({ target: older });

    expect(await screen.findByText(reason, SHOWN)).toBeTruthy();
    expect(screen.queryByText(/was removed/, SHOWN)).toBeNull();
  });

  it("cancels a waiting link without unlinking anything", async () => {
    const { onCancelled } = show({ initialCode: code() });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Cancel link" })));

    expect(messagingClient.cancelLinkRequest).toHaveBeenCalledWith("b1", "acct-1");
    expect(messagingClient.releaseBridgeIdentity).not.toHaveBeenCalled();
    expect(onCancelled).toHaveBeenCalledOnce();
  });

  it("withdraws only the code when confirming an older link", async () => {
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([linkedIdentity({ id: "acct-1", verified: false })]);
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    show({ target: older, initialCode: code() });
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: "Cancel confirmation" })),
    );

    expect(messagingClient.cancelLinkRequest).toHaveBeenCalledWith("b1", "acct-1");
    expect(messagingClient.releaseBridgeIdentity).not.toHaveBeenCalled();
  });

  it("notices a link cancelled somewhere else and offers to start again", async () => {
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    const { onStartAgain } = show({ initialCode: code() });

    expect(await screen.findByText(/The link to @ada was cancelled/, SHOWN)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Start again" }));
    expect(onStartAgain).toHaveBeenCalledOnce();
  });

  it("does not call a link cancelled when it was confirmed between the two reads", async () => {
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    // The first read of the linked accounts predates the code being posted;
    // the read that settles it finds the link.
    vi.mocked(messagingClient.myIdentities)
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([])
      .mockResolvedValue([linkedIdentity({ id: "acct-1" })]);
    show({ initialCode: code() });

    expect(await screen.findByText("Linked to @ada.", SHOWN)).toBeTruthy();
    expect(screen.queryByText(/was cancelled/, SHOWN)).toBeNull();
  });

  it("says when the code has expired and offers a new one", async () => {
    show({ initialCode: code({ expires_in_seconds: 0 }) });

    expect(await screen.findByText(/This code has expired/, SHOWN)).toBeTruthy();
    expect((screen.getByRole("button", { name: "Copy command" }) as HTMLButtonElement).disabled).toBe(true);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Get a new code" })));
    expect(messagingClient.issueLinkCode).toHaveBeenCalledOnce();
  });

  it("shows Switch's reason when a code is refused", async () => {
    vi.mocked(messagingClient.issueLinkCode).mockRejectedValue(
      new Error("This account cannot be linked to anyone. It is a bot."),
    );
    show();

    expect(await screen.findByText("This account cannot be linked to anyone. It is a bot.")).toBeTruthy();
  });

  it("opens the app to post the code in, where Switch knows its address", () => {
    render(
      <LinkConfirmation
        app={{ ...app, home_url: "https://acme.slack.com" }}
        target={pending}
        initialCode={code()}
        onBusy={vi.fn()}
        onAnnounce={vi.fn()}
        onConfirmed={vi.fn()}
        onCancelled={vi.fn()}
        onStartAgain={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Open in Acme Slack" }));
    expect(openChannelLink).toHaveBeenCalledWith("https://acme.slack.com");
    expect(screen.queryByRole("link", { name: "or open in browser" })).toBeNull();
  });

  it("shows the code without a fold when no message went out", () => {
    show({ initialCode: code() });

    expect(screen.getByTestId("link-code").textContent).toBe("ABCD-EFGH");
    expect(screen.queryByRole("button", { name: /Use a code instead/ })).toBeNull();
  });

  it("says why when the app's address is one it cannot open", () => {
    vi.mocked(openChannelLink).mockImplementationOnce(() => {
      throw new Error("Switch was given a channel link it does not recognise, so it was not opened.");
    });
    show({ initialCode: code(), app: { ...app, home_url: "unknown-app://acme" } });

    fireEvent.click(screen.getByRole("button", { name: "Open in Acme Slack" }));

    expect(screen.getByText("Switch was given a channel link it does not recognise, so it was not opened.")).toBeTruthy();
  });

  it("does not spin when the first code is refused, and Cancel still closes", async () => {
    vi.mocked(messagingClient.issueLinkCode).mockRejectedValue(new Error("Bridge is not running — cannot check this account"));
    vi.mocked(messagingClient.cancelLinkRequest).mockRejectedValue(
      new ApiError(404, "That user has no link to this account waiting to be confirmed", "That user has no link to this account waiting to be confirmed"),
    );
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    vi.mocked(messagingClient.myIdentities).mockResolvedValue([linkedIdentity({ id: "acct-1", verified: false })]);
    const { onCancelled } = show({ target: older });

    expect(await screen.findByText("Bridge is not running — cannot check this account")).toBeTruthy();
    expect(screen.queryByText("Getting a code…")).toBeNull();
    expect(screen.getByText("No code yet.")).toBeTruthy();
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: "Cancel confirmation" })),
    );
    expect(onCancelled).toHaveBeenCalledOnce();
  });

  it("says so when it can no longer tell whether the code was posted", async () => {
    vi.mocked(messagingClient.myIdentities).mockRejectedValue(new Error("Not authenticated"));
    show({ initialCode: code() });

    expect(await screen.findByText(/Can't check whether the link was confirmed: Not authenticated/)).toBeTruthy();
  });

  it("asks again when the read that settles a cancellation fails", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
    vi.mocked(messagingClient.myIdentities)
      // The two reads on open (React runs the effect twice here) find nothing.
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([])
      // The settling read fails once, then the next one finds nothing too.
      .mockRejectedValueOnce(new Error("Network error"))
      .mockResolvedValue([]);
    show({ initialCode: code() });
    await waitFor(() => expect(screen.getByText(/Can't check whether the link was confirmed: Network error/)).toBeTruthy());

    // The next poll asks again, and this time it settles.
    await act(async () => vi.advanceTimersByTime(3100));

    expect(await screen.findByText(/The link to @ada was cancelled/, SHOWN)).toBeTruthy();
    vi.useRealTimers();
  });

  describe("with a message to tap", () => {
    const sent = (overrides: Partial<LinkPrompt> = {}) =>
      code({ prompt: { number: 42, sent: true, unavailable_reason: null, link: "https://acme.slack.com/archives/D1", ...overrides } });

    it("leads with the number to tap, and folds the code away as the fallback", () => {
      show({ initialCode: sent() });

      expect(screen.getByText("We sent @ada a direct message on Slack. Tap 42 there to finish linking.")).toBeTruthy();
      expect(screen.getByTestId("link-prompt-number").textContent).toBe("42");
      expect(screen.getByRole("button", { name: "Open Slack" })).toBeTruthy();
      expect(screen.queryByTestId("link-code")).toBeNull();
      expect(screen.queryByText(/Post this code/)).toBeNull();
      expect(screen.getByRole("button", { name: "Send again" })).toBeTruthy();
      expect(screen.getByText(/Waiting for confirmation. The code expires at/)).toBeTruthy();
    });

    it("shows the code when asked, and folds it away again", async () => {
      show({ initialCode: sent() });
      const fold = screen.getByRole("button", { name: "Didn't get the message? Use a code instead" });
      expect(fold.getAttribute("aria-expanded")).toBe("false");

      fireEvent.click(fold);

      expect(fold.getAttribute("aria-expanded")).toBe("true");
      expect(screen.getByText("Post this code from that account instead:")).toBeTruthy();
      expect(screen.getByTestId("link-code").textContent).toBe("ABCD-EFGH");
      expect(screen.getByText(/from that account in any channel Switch is in/)).toBeTruthy();
      expect(screen.getByRole("button", { name: "Copy command" })).toBeTruthy();

      fireEvent.click(fold);

      expect(fold.getAttribute("aria-expanded")).toBe("false");
      await waitFor(() => expect(screen.queryByTestId("link-code")).toBeNull());
    });

    it("opens the message in the platform's app", () => {
      show({ initialCode: sent() });

      fireEvent.click(screen.getByRole("button", { name: "Open Slack" }));

      expect(openChannelLink).toHaveBeenCalledWith("https://acme.slack.com/archives/D1");
    });

    it("opens a Discord direct message in the app, with the browser one click away", () => {
      const dm = "https://discord.com/channels/@me/111/222";
      show({
        app: bridgeDetail({ bridge_id: "b1", display_name: "Louis212's server", bridge_type: "discord" }),
        initialCode: sent({ link: dm }),
      });

      expect(screen.getByText("We sent @ada a direct message on Discord. Tap 42 there to finish linking.")).toBeTruthy();
      expect(screen.queryByText(/Louis212's server/)).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Open Discord" }));
      expect(openChannelLink).toHaveBeenCalledWith(dm);
      const browser = screen.getByRole("link", { name: "or open in browser" });
      expect(browser.getAttribute("href")).toBe(dm);
      expect(browser.getAttribute("target")).toBe("_blank");
    });

    it("asks the confirmation of an older link the same way", () => {
      show({ target: older, initialCode: sent() });
      expect(screen.getByText(/Tap 42 there to confirm the link. The link keeps working meanwhile./)).toBeTruthy();
    });

    it("says why no message went out, and shows the code as the way", () => {
      show({
        initialCode: code({
          prompt: { number: 42, sent: false, unavailable_reason: "Teams can't send one.", link: null },
        }),
      });

      expect(screen.getByText("Couldn't message @ada directly: Teams can't send one.")).toBeTruthy();
      expect(screen.queryByTestId("link-prompt-number")).toBeNull();
      expect(screen.getByText("To finish linking @ada, post this from that account in Acme Slack.")).toBeTruthy();
      expect(screen.getByRole("button", { name: "Get a new code" })).toBeTruthy();
    });

    it("says a link dropped while the message was up may have gone from that message", async () => {
      vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
      show({ initialCode: sent() });

      expect(
        await screen.findByText(
          "The link to @ada was cancelled, perhaps from the direct message on Slack, so its code no longer works.",
          SHOWN,
        ),
      ).toBeTruthy();
    });

    it("notices an older link removed by Not me, though it was never pending", async () => {
      vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
      vi.mocked(messagingClient.myIdentities)
        .mockResolvedValueOnce([linkedIdentity({ id: "acct-1", verified: false })])
        .mockResolvedValueOnce([linkedIdentity({ id: "acct-1", verified: false })])
        .mockResolvedValue([]);
      vi.mocked(messagingClient.issueLinkCode).mockResolvedValue(sent({ number: 17 }));
      show({ target: older, initialCode: sent() });
      await screen.findByTestId("link-prompt-number");

      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Send again" })));

      expect(
        await screen.findByText(
          "The link to @ada was removed, perhaps from the direct message on Slack, so it no longer counts.",
          SHOWN,
        ),
      ).toBeTruthy();
    });

    it("notices a wrong number tapped while confirming an older link, which keeps it", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
      vi.mocked(messagingClient.myIdentities).mockResolvedValue([
        linkedIdentity({ id: "acct-1", verified: false, awaiting_confirmation: true }),
      ]);
      show({ target: older, initialCode: sent() });
      await waitFor(() => expect(messagingClient.myIdentities).toHaveBeenCalled());
      await act(async () => {});

      // A wrong number: the request goes, and the link stays.
      vi.mocked(messagingClient.myIdentities).mockResolvedValue([
        linkedIdentity({ id: "acct-1", verified: false, awaiting_confirmation: false }),
      ]);
      await act(async () => vi.advanceTimersByTime(3100));

      expect(
        await screen.findByText(
          /The confirmation was cancelled, perhaps by tapping a different number in the direct message on Slack/,
          SHOWN,
        ),
      ).toBeTruthy();
      expect(screen.getByText(/The link to @ada still works/, SHOWN)).toBeTruthy();
      expect(screen.getByRole("button", { name: "Send again" })).toBeTruthy();
      vi.useRealTimers();
    });

    it("does not call a confirmation cancelled on an answer to a question asked before the new code", async () => {
      vi.mocked(messagingClient.myPendingIdentities).mockResolvedValue([]);
      // The reads on open answer "waiting" about the code being replaced...
      let answerOld: (value: LinkedIdentity[]) => void = () => {};
      vi.mocked(messagingClient.myIdentities).mockImplementation(() => new Promise((resolve) => (answerOld = resolve)));
      vi.mocked(messagingClient.issueLinkCode).mockResolvedValue(sent({ number: 61 }));
      show({ target: older, initialCode: sent() });

      // ...and land after Send again, whose own read says nothing waits yet.
      vi.mocked(messagingClient.myIdentities).mockResolvedValue([
        linkedIdentity({ id: "acct-1", verified: false, awaiting_confirmation: false }),
      ]);
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Send again" })));
      await act(async () => answerOld([linkedIdentity({ id: "acct-1", verified: false, awaiting_confirmation: true })]));
      await act(async () => {});

      expect(screen.queryByText(/The confirmation was cancelled/, SHOWN)).toBeNull();
      expect(screen.getByTestId("link-prompt-number").textContent).toBe("61");
    });

    it("replaces the number and the code with Send again", async () => {
      show({ initialCode: sent() });
      fireEvent.click(screen.getByRole("button", { name: /Use a code instead/ }));

      vi.mocked(messagingClient.issueLinkCode).mockResolvedValue({ ...sent({ number: 77 }), code: "NEWC-0DE1" });
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Send again" })));

      await waitFor(() => expect(screen.getByTestId("link-prompt-number").textContent).toBe("77"));
      expect(screen.getByTestId("link-code").textContent).toBe("NEWC-0DE1");
      expect(messagingClient.issueLinkCode).toHaveBeenCalledWith("b1", "acct-1");
    });

    it("falls back to the code, saying why, when Send again can send no message", async () => {
      show({ initialCode: sent() });
      vi.mocked(messagingClient.issueLinkCode).mockResolvedValue(
        code({
          code: "LAST-CODE",
          prompt: { number: 12, sent: false, unavailable_reason: "This account has had three messages this hour.", link: null },
        }),
      );

      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Send again" })));

      await waitFor(() =>
        expect(screen.getByText("Couldn't message @ada directly: This account has had three messages this hour.")).toBeTruthy(),
      );
      expect(screen.queryByTestId("link-prompt-number")).toBeNull();
      expect(screen.getByTestId("link-code").textContent).toBe("LAST-CODE");
      expect(screen.getByRole("button", { name: "Get a new code" })).toBeTruthy();
    });

    it("says an expired message and code have expired, and steps the open button back", () => {
      show({ initialCode: { ...sent(), expires_in_seconds: 0 } });

      expect(screen.getByText(/This code has expired. Send again to finish linking./)).toBeTruthy();
      expect(screen.getByRole("button", { name: "Send again" }).className).toMatch(/contained/i);
      expect(screen.getByRole("button", { name: "Open Slack" }).className).toMatch(/outlined/i);
    });

    it("opens the app itself where the message has no link of its own", () => {
      show({ initialCode: sent({ link: null }), app: { ...app, home_url: "https://acme.slack.com" } });
      fireEvent.click(screen.getByRole("button", { name: "Open Slack" }));
      expect(openChannelLink).toHaveBeenCalledWith("https://acme.slack.com");
    });

    it("tells a screen reader which number to tap", () => {
      const { onAnnounce } = show({ initialCode: sent() });
      expect(onAnnounce).toHaveBeenLastCalledWith("We sent @ada a direct message on Slack. Tap 42 there.");
    });
  });
});
