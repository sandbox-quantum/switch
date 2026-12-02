import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FreeBetaButton, freeBetaShownKey } from "./FreeBeta";

const auth = vi.hoisted(() => ({
  current: {
    user: { id: "me" } as { id: string } | null,
    session: { tenant: { id: "t1" } },
    capabilities: { features: { switch_cloud: true } as Record<string, boolean> },
  },
}));
vi.mock("../data/AuthContext", () => ({ useAuth: () => auth.current }));

const TITLE = "Build your human-agent hybrid team now.";

beforeEach(() => {
  localStorage.clear();
  auth.current.user = { id: "me" };
  auth.current.capabilities.features.switch_cloud = true;
});

afterEach(cleanup);

describe("FreeBetaButton", () => {
  it("opens the Free Beta by itself once on Switch Cloud, and never again for that person and workspace", () => {
    render(<FreeBetaButton />);
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
    expect(screen.getByText("Free until 9 Mar 2027")).toBeTruthy();
    expect(localStorage.getItem(freeBetaShownKey("me", "t1"))).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    cleanup();

    render(<FreeBetaButton />);
    expect(screen.queryByRole("dialog")).toBeNull();
    // The pill still opens it.
    fireEvent.click(screen.getByRole("button", { name: "Free Beta" }));
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
  });

  it("opens by itself once more for the same person in another workspace", () => {
    localStorage.setItem(freeBetaShownKey("me", "t0"), "2026-01-01");
    render(<FreeBetaButton />);
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
  });

  it("stays shut on a server someone hosts themselves", () => {
    auth.current.capabilities.features.switch_cloud = false;
    render(<FreeBetaButton />);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(localStorage.getItem(freeBetaShownKey("me", "t1"))).toBeNull();
  });
});
