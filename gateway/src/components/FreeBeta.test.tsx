import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FreeBetaButton, FreeBetaProvider, freeBetaShownKey, useFreeBetaOpeningByItself } from "./FreeBeta";

const auth = vi.hoisted(() => ({
  current: {
    user: { id: "me" } as { id: string } | null,
    session: { tenant: { id: "t1" }, free_beta_seen: false as boolean | undefined },
    capabilities: { features: { switch_cloud: true } as Record<string, boolean> },
  },
}));
vi.mock("../data/AuthContext", () => ({ useAuth: () => auth.current }));

const account = vi.hoisted(() => ({
  markFreeBetaSeen: vi.fn(),
}));
vi.mock("../data/clients", () => ({ accountClient: account }));

const TITLE = "Switch and your agents, always on.";

/** Records whether the Free Beta said it was opening by itself, render by render. */
function Probe({ seen }: { seen: boolean[] }) {
  seen.push(useFreeBetaOpeningByItself());
  return null;
}

function Pill({ seen, mayOpenByItself }: { seen: boolean[]; mayOpenByItself: boolean }) {
  return (
    <FreeBetaProvider mayOpenByItself={mayOpenByItself}>
      <FreeBetaButton />
      <Probe seen={seen} />
    </FreeBetaProvider>
  );
}

function renderPill(seen: boolean[] = [], mayOpenByItself = true) {
  return render(<Pill seen={seen} mayOpenByItself={mayOpenByItself} />);
}

beforeEach(() => {
  localStorage.clear();
  auth.current.user = { id: "me" };
  auth.current.session.free_beta_seen = false;
  auth.current.capabilities.features.switch_cloud = true;
  account.markFreeBetaSeen.mockReset();
  account.markFreeBetaSeen.mockResolvedValue({ free_beta_seen: true });
});

afterEach(cleanup);

describe("FreeBetaButton", () => {
  it("opens the Free Beta by itself on Switch Cloud for someone who has not seen it, and records that they have", () => {
    renderPill();
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
    expect(screen.getByText("Free until 9 Mar 2027")).toBeTruthy();
    expect(account.markFreeBetaSeen).toHaveBeenCalledTimes(1);
    expect(localStorage.getItem(freeBetaShownKey("me", "t1"))).not.toBeNull();
  });

  it("stays shut once the server says it was seen, here or in Switch Console, though the pill still opens it", () => {
    auth.current.session.free_beta_seen = true;
    renderPill();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(account.markFreeBetaSeen).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Free Beta" }));
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
  });

  it("does not open again in this browser before the server's answer says it was seen", () => {
    renderPill();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    cleanup();

    renderPill();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("records it on the server when only this browser remembers showing it", () => {
    localStorage.setItem(freeBetaShownKey("me", "t1"), "2026-01-01");
    renderPill();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(account.markFreeBetaSeen).toHaveBeenCalledTimes(1);
  });

  it("opens for the same person in another workspace while the server says they have not seen it", () => {
    localStorage.setItem(freeBetaShownKey("me", "t0"), "2026-01-01");
    renderPill();
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
  });

  it("opens on a server from before the marker without asking it to record one", () => {
    auth.current.session.free_beta_seen = undefined;
    renderPill();
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
    expect(account.markFreeBetaSeen).not.toHaveBeenCalled();
  });

  it("still opens, saying so in the console, when the server cannot record it", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    account.markFreeBetaSeen.mockRejectedValue(new Error("502 Bad Gateway"));
    renderPill();
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
    await waitFor(() => expect(warn).toHaveBeenCalled());
    warn.mockRestore();
  });

  it("waits to open by itself until it may, and says it is opening only then", () => {
    const seen: boolean[] = [];
    const { rerender } = renderPill(seen, false);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(account.markFreeBetaSeen).not.toHaveBeenCalled();
    expect(seen.some((held) => held)).toBe(false);
    rerender(<Pill seen={seen} mayOpenByItself />);
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
    expect(seen.at(-1)).toBe(true);
    expect(account.markFreeBetaSeen).toHaveBeenCalledTimes(1);
  });

  it("stays shut on a server someone hosts themselves", () => {
    auth.current.capabilities.features.switch_cloud = false;
    renderPill();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(localStorage.getItem(freeBetaShownKey("me", "t1"))).toBeNull();
    expect(account.markFreeBetaSeen).not.toHaveBeenCalled();
  });

  it("says it is opening by itself from the first frame until it is closed", () => {
    const seen: boolean[] = [];
    renderPill(seen);
    expect(seen.every((held) => held)).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(seen.at(-1)).toBe(false);
  });

  it("does not say so when opened from the pill", () => {
    localStorage.setItem(freeBetaShownKey("me", "t1"), "2026-01-01");
    const seen: boolean[] = [];
    renderPill(seen);
    fireEvent.click(screen.getByRole("button", { name: "Free Beta" }));
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
    expect(seen.some((held) => held)).toBe(false);
  });

  it("does not say so on a server someone hosts themselves", () => {
    auth.current.capabilities.features.switch_cloud = false;
    const seen: boolean[] = [];
    renderPill(seen);
    expect(seen.some((held) => held)).toBe(false);
  });
});
