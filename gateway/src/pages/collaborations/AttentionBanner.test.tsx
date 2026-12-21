import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import AttentionBanner from "./AttentionBanner";

describe("AttentionBanner", () => {
  afterEach(() => cleanup());

  it("renders the connection name and the attention message", () => {
    render(
      <AttentionBanner
        displayName="Acme Corp"
        message="Microsoft says Switch is no longer approved in this organisation."
        action={null}
      />,
    );

    expect(screen.getByText("Acme Corp:")).toBeTruthy();
    expect(
      screen.getByText(
        /Microsoft says Switch is no longer approved in this organisation\./,
      ),
    ).toBeTruthy();
  });

  it("offers its action when there is one, and calls back on click", () => {
    const onClick = vi.fn();
    render(
      <AttentionBanner
        displayName="Acme Corp"
        message="Approval was withdrawn."
        action={{ label: "Approve again", busy: false, onClick }}
      />,
    );

    const button = screen.getByRole("button", { name: "Approve again" });
    fireEvent.click(button);
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it("has no action when nothing here can fix it", () => {
    render(
      <AttentionBanner displayName="Acme Corp" message="Approval was withdrawn." action={null} />,
    );

    expect(screen.queryByRole("button")).toBeNull();
  });
});
