import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { InstalledApp } from "@switch-console/switch-client/contracts/messaging";
import { afterEach, describe, expect, it, vi } from "vitest";
import { messagingClient } from "../../data/clients";
import DisconnectAppDialog from "./DisconnectAppDialog";

vi.mock("../../data/clients", () => ({ messagingClient: { disconnectApp: vi.fn() } }));

const install: InstalledApp = {
  id: "i1",
  platform: "teams",
  external_workspace_id: "org-123",
  status: "active",
  scopes: "ChannelMessage.Send",
  bridge_id: "b1",
  installed_at: "2026-01-01",
  ended_at: null,
  can_disconnect: true,
};

describe("DisconnectAppDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("names Microsoft Teams and the admin centers, and does not claim a token is revoked", () => {
    render(
      <DisconnectAppDialog
        install={install}
        onClose={() => {}}
        onDisconnected={() => {}}
      />,
    );

    // The dialog renders through a portal, so it lands outside `container`
    // and has to be read off `document.body` instead.
    const text = document.body.textContent ?? "";
    expect(text).toContain("Microsoft Teams organisation");
    expect(text).toContain("Teams admin center");
    expect(text).toContain("Microsoft Entra admin center");
    expect(text).not.toContain("access token is revoked");
  });

  it("uses the default, token-revoking copy for a platform with no entry of its own", () => {
    render(
      <DisconnectAppDialog
        install={{ ...install, platform: "slack" }}
        onClose={() => {}}
        onDisconnected={() => {}}
      />,
    );

    expect(document.body.textContent ?? "").toContain("access token is revoked");
  });

  it("tells the admin to remove Switch from the phone's linked devices for Signal", () => {
    render(
      <DisconnectAppDialog
        install={{ ...install, platform: "signal", name: "+15550100" }}
        onClose={() => {}}
        onDisconnected={() => {}}
      />,
    );

    const text = document.body.textContent ?? "";
    expect(text).toContain("Signal account");
    expect(text).toContain("+15550100");
    expect(text).toContain("remove ‘Switch’ under Settings → Linked devices on the phone");
    expect(text).not.toContain("access token is revoked");
  });

  it("says what disconnecting left that the server can't remove, then closes", async () => {
    const said =
      "This server's official Signal app is turned off, so Switch's copy of the account was not deleted from the daemon that held it.";
    vi.mocked(messagingClient.disconnectApp).mockResolvedValue({
      ...install,
      platform: "signal",
      status: "disconnected",
      left_behind: said,
    });
    const onDisconnected = vi.fn();
    render(
      <DisconnectAppDialog
        install={{ ...install, platform: "signal", name: "+15550100" }}
        onClose={() => {}}
        onDisconnected={onDisconnected}
      />,
    );

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Disconnect" })));

    expect(await screen.findByText(said)).toBeTruthy();
    expect(onDisconnected).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(onDisconnected).toHaveBeenCalledTimes(1);
  });

  it("closes straight away when nothing was left behind", async () => {
    vi.mocked(messagingClient.disconnectApp).mockResolvedValue({ ...install, status: "disconnected", left_behind: null });
    const onDisconnected = vi.fn();
    render(<DisconnectAppDialog install={install} onClose={() => {}} onDisconnected={onDisconnected} />);

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Disconnect" })));

    expect(onDisconnected).toHaveBeenCalledTimes(1);
  });
});
