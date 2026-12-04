import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "../../data/AuthContext";
import { keepInviteForConfirmation, readPendingInvite } from "../../data/sessionState";
import ConfirmEmailPage from "./ConfirmEmailPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

const refresh = vi.fn();

function confirming(email = "ivy@example.com") {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify({ email, already_confirmed: false }), { status: 200 })),
  );
}

beforeEach(() => {
  vi.mocked(useAuth).mockReturnValue({
    refresh,
    session: { user: { id: "u1", name: "Ivy", email: "ivy@example.com", is_operator: false } },
  } as unknown as ReturnType<typeof useAuth>);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  refresh.mockReset();
  window.sessionStorage.clear();
  window.localStorage.clear();
});

describe("ConfirmEmailPage", () => {
  it("goes on to the invitation that asked for the confirmation, from another tab", async () => {
    keepInviteForConfirmation("tok", "u1");
    confirming();
    render(<ConfirmEmailPage token="confirm-token" />);

    fireEvent.click(await screen.findByRole("button", { name: "Continue to your invitation" }));

    await waitFor(() => expect(refresh).toHaveBeenCalled());
    expect(readPendingInvite()).toBe("tok");
    expect(window.localStorage.getItem("switch.inviteAwaitingConfirmation")).toBeNull();
  });

  it("carries on as before with no invitation waiting", async () => {
    confirming();
    render(<ConfirmEmailPage token="confirm-token" />);

    fireEvent.click(await screen.findByRole("button", { name: "Continue" }));

    await waitFor(() => expect(refresh).toHaveBeenCalled());
    expect(readPendingInvite()).toBeNull();
  });

  it("leaves an invitation kept for someone else on this browser alone", async () => {
    keepInviteForConfirmation("theirs", "u2");
    confirming();
    render(<ConfirmEmailPage token="confirm-token" />);

    fireEvent.click(await screen.findByRole("button", { name: "Continue" }));

    await waitFor(() => expect(refresh).toHaveBeenCalled());
    expect(readPendingInvite()).toBeNull();
    expect(JSON.parse(window.localStorage.getItem("switch.inviteAwaitingConfirmation")!).userId).toBe("u2");
  });

  it("drops an invitation kept for longer than the confirmation link lasts", async () => {
    window.localStorage.setItem(
      "switch.inviteAwaitingConfirmation",
      JSON.stringify({ token: "old", userId: "u1", savedAt: Date.now() - 25 * 60 * 60 * 1000 }),
    );
    confirming();
    render(<ConfirmEmailPage token="confirm-token" />);

    expect(await screen.findByRole("button", { name: "Continue" })).toBeTruthy();
    expect(window.localStorage.getItem("switch.inviteAwaitingConfirmation")).toBeNull();
  });
});
