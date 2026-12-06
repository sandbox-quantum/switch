import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import BuddyFrame, { firstNameOf } from "./BuddyFrame";

const auth = vi.hoisted(() => ({
  user: { id: "u1", email: "ada@example.com" },
  logout: vi.fn(),
  linkNotice: null,
  dismissLinkNotice: vi.fn(),
}));
vi.mock("../../data/AuthContext", () => ({ useAuth: () => auth }));

afterEach(cleanup);

// Without `matchMedia`, motion takes it that the person wants motion: buddy types.
describe("BuddyFrame", () => {
  it("has buddy say its lines in turn, then shows the step's card", async () => {
    render(
      <BuddyFrame carriedLineId={null} lastLineId={null} cardDelay={0} exit={null} actions={null} leaving={false} intro={null} step="one" title="Step one" lines={["Hello there!", "Here is the first step."]}>
        <p>The first card</p>
      </BuddyFrame>,
    );
    expect(screen.getByRole("heading", { name: "Step one" })).toBeTruthy();
    expect(screen.queryByText("The first card")).toBeNull();
    expect(await screen.findByText("Here is the first step.", undefined, { timeout: 3000 })).toBeTruthy();
    expect(await screen.findByText("The first card", undefined, { timeout: 3000 })).toBeTruthy();
    expect(screen.getByText("Hello there!")).toBeTruthy();
  });

  it("keeps buddy on screen when the step changes, with new lines and a new card", async () => {
    const { rerender } = render(
      <BuddyFrame carriedLineId={null} lastLineId={null} cardDelay={0} exit={null} actions={null} leaving={false} intro={null} step="one" title="Step one" lines={["Hello there!"]}>
        <p>The first card</p>
      </BuddyFrame>,
    );
    expect(await screen.findByText("The first card", undefined, { timeout: 3000 })).toBeTruthy();
    rerender(
      <BuddyFrame carriedLineId={null} lastLineId={null} cardDelay={0} exit={null} actions={null} leaving={false} intro={null} step="two" title="Step two" lines={["On to the next one."]}>
        <p>The second card</p>
      </BuddyFrame>,
    );
    expect(await screen.findByText("The second card", undefined, { timeout: 3000 })).toBeTruthy();
    expect(await screen.findByText("On to the next one.", undefined, { timeout: 3000 })).toBeTruthy();
    await waitFor(() => expect(screen.queryByText("Hello there!")).toBeNull());
    expect(screen.queryByText("The first card")).toBeNull();
  });
});

describe("firstNameOf", () => {
  it("is the first word of a name, or null without one", () => {
    expect(firstNameOf("Ada Lovelace")).toBe("Ada");
    expect(firstNameOf("  Grace  ")).toBe("Grace");
    expect(firstNameOf("")).toBeNull();
    expect(firstNameOf(null)).toBeNull();
  });
});
