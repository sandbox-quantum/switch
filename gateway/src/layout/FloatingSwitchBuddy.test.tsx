import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import FloatingSwitchBuddy, {
  shouldHideFloatingBuddy,
  suggestionsForRoute,
} from "./FloatingSwitchBuddy";

const askBuddyMock = vi.fn();
let mockHasBuddy = true;

vi.mock("@switch-console/chat-ui/host", () => ({
  useOptionalChatHost: () =>
    mockHasBuddy
      ? {
          useAskBuddy: () => askBuddyMock,
        }
      : {
          useAskBuddy: () => null,
        },
}));

vi.mock("@switch-console/chat-ui/components/buddy-mark", () => ({
  BuddyMark: () => <span data-testid="buddy-mark" />,
}));

describe("FloatingSwitchBuddy", () => {
  afterEach(() => {
    cleanup();
    askBuddyMock.mockReset();
    mockHasBuddy = true;
  });

  it("hides on chat and get-started routes", () => {
    expect(shouldHideFloatingBuddy("/chats/agents/b1")).toBe(true);
    expect(shouldHideFloatingBuddy("/get-started")).toBe(true);
    expect(shouldHideFloatingBuddy("/templates")).toBe(false);
    expect(shouldHideFloatingBuddy("/connectors")).toBe(false);
  });

  it("renders nothing when the user has no switch-buddy", () => {
    mockHasBuddy = false;
    const { container } = render(
      <MemoryRouter initialEntries={["/templates"]}>
        <FloatingSwitchBuddy />
      </MemoryRouter>,
    );
    expect(container.innerHTML).toBe("");
  });

  it("opens route-aware drawer on /templates and sends a suggestion with page context", () => {
    render(
      <MemoryRouter initialEntries={["/templates"]}>
        <FloatingSwitchBuddy />
      </MemoryRouter>,
    );

    const fab = screen.getByRole("button", { name: "Ask Switch Buddy" });
    fireEvent.click(fab);

    const firstPrompt = suggestionsForRoute("/templates")[0];
    fireEvent.click(screen.getByText(firstPrompt));

    expect(askBuddyMock).toHaveBeenCalledTimes(1);
    expect(askBuddyMock).toHaveBeenCalledWith(`${firstPrompt}\n\n(Asked from /templates)`);
    expect(screen.queryByRole("dialog", { name: "Ask Switch Buddy" })).toBeNull();
  });

  it("sends free-text input and closes on Escape", () => {
    render(
      <MemoryRouter initialEntries={["/rooms/r-42"]}>
        <FloatingSwitchBuddy />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Ask Switch Buddy" }));
    const input = screen.getByLabelText("Message Switch Buddy");
    fireEvent.change(input, { target: { value: "Treat billing/ as high risk" } });
    fireEvent.click(screen.getByRole("button", { name: "Send to Switch Buddy" }));

    expect(askBuddyMock).toHaveBeenCalledWith(
      "Treat billing/ as high risk\n\n(Asked from /rooms/r-42)",
    );

    // Re-open and press Escape to close
    fireEvent.click(screen.getByRole("button", { name: "Ask Switch Buddy" }));
    expect(screen.getByRole("dialog", { name: "Ask Switch Buddy" })).toBeTruthy();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Ask Switch Buddy" })).toBeNull();
  });
});
