import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FreeBetaButton, FreeBetaProvider, freeBetaShownKey, useFreeBetaOpeningByItself } from "./FreeBeta";

const auth = vi.hoisted(() => ({
  current: {
    user: { id: "me" } as { id: string } | null,
    session: { tenant: { id: "t1" } },
    capabilities: { features: { switch_cloud: true } as Record<string, boolean> },
  },
}));
vi.mock("../data/AuthContext", () => ({ useAuth: () => auth.current }));

const TITLE = "Build your human-agent hybrid team now.";

/** Records whether the Free Beta said it was opening by itself, render by render. */
function Probe({ seen }: { seen: boolean[] }) {
  seen.push(useFreeBetaOpeningByItself());
  return null;
}

function renderPill(seen: boolean[] = []) {
  return render(
    <FreeBetaProvider>
      <FreeBetaButton />
      <Probe seen={seen} />
    </FreeBetaProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  auth.current.user = { id: "me" };
  auth.current.capabilities.features.switch_cloud = true;
});

afterEach(cleanup);

describe("FreeBetaButton", () => {
  it("opens the Free Beta by itself once on Switch Cloud, and never again for that person and workspace", () => {
    renderPill();
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
    expect(screen.getByText("Free until 9 Mar 2027")).toBeTruthy();
    expect(localStorage.getItem(freeBetaShownKey("me", "t1"))).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    cleanup();

    renderPill();
    expect(screen.queryByRole("dialog")).toBeNull();
    // The pill still opens it.
    fireEvent.click(screen.getByRole("button", { name: "Free Beta" }));
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
  });

  it("opens by itself once more for the same person in another workspace", () => {
    localStorage.setItem(freeBetaShownKey("me", "t0"), "2026-01-01");
    renderPill();
    expect(screen.getByRole("dialog", { name: TITLE })).toBeTruthy();
  });

  it("stays shut on a server someone hosts themselves", () => {
    auth.current.capabilities.features.switch_cloud = false;
    renderPill();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(localStorage.getItem(freeBetaShownKey("me", "t1"))).toBeNull();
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
