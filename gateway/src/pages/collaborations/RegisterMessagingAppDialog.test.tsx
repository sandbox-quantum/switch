import { INSTALL_POLL_INTERVAL_MS } from "@switch-console/chat-ui/components/connect-messaging-app";
import { LINK_POLL_INTERVAL_MS } from "@switch-console/chat-ui/components/link-device-panel";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import RegisterMessagingAppDialog from "./RegisterMessagingAppDialog";

const api = vi.hoisted(() => {
  class ApiError extends Error {
    constructor(
      readonly status: number,
      readonly detail: unknown,
      message: string,
    ) {
      super(message);
    }
  }
  return {
    ApiError,
    createBridge: vi.fn(),
    fetchBridgeTypes: vi.fn(),
    fetchInstallablePlatforms: vi.fn(),
    beginChatClaim: vi.fn(),
    beginAppInstall: vi.fn(),
    fetchBridges: vi.fn(),
    fetchSlackOwnAppSetup: vi.fn(),
    checkSlackTokens: vi.fn(),
    beginMessagingAppLink: vi.fn(),
    fetchMessagingAppLink: vi.fn(),
    cancelMessagingAppLink: vi.fn(),
    checkSignalDaemon: vi.fn(),
  };
});
vi.mock("../../data/api", () => api);
vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({ session: { tenant: { id: "t-1", name: "Acme" } }, canAdminTenant: true }),
}));
vi.mock("../chats/WebChatHost", () => ({
  useWebBridgeIcons: () => ({ BridgeIcon: () => null, hasBridgeIcon: () => false }),
}));

const TOKEN = { type: "string", format: "password" };

const TYPES = [
  {
    key: "slack",
    config_schema: {
      type: "object",
      properties: {
        bot_token: { ...TOKEN, title: "Bot Token" },
        app_token: { ...TOKEN, title: "App Token" },
        workspace_id: { type: "string", title: "Workspace Id" },
      },
      required: ["workspace_id"],
    },
    channel_creation_supported: true,
    docs_slug: "slack",
    directory_search_supported: true,
  },
  {
    key: "discord",
    config_schema: {
      type: "object",
      properties: {
        bot_token: { type: "string", title: "Bot Token" },
        guild_id: { type: "string", title: "Guild Id" },
      },
      required: ["guild_id"],
    },
    channel_creation_supported: true,
    docs_slug: "discord",
    directory_search_supported: true,
  },
];

const SIGNAL_TYPE = {
  key: "signal",
  config_schema: {
    type: "object",
    properties: {
      daemon_url: { anyOf: [{ type: "string" }, { type: "null" }], title: "Daemon Url" },
      daemon_secret: { anyOf: [{ type: "string", format: "password" }, { type: "null" }], title: "Daemon Secret" },
      account: { type: "string", title: "Account" },
    },
    required: ["account"],
  },
  channel_creation_supported: false,
  docs_slug: "signal",
  directory_search_supported: false,
};

const QR = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><path d="M0 0h1v1H0z"/></svg>';

function started(id: string, secondsLeft = 90) {
  return {
    kind: "started",
    link: { id, qrSvg: QR, secondsLeft },
  };
}

function link(overrides: Record<string, unknown>) {
  return {
    id: "l-1",
    status: "waiting_for_scan",
    expiresAt: new Date(Date.now() + 90_000).toISOString(),
    error: null,
    account: null,
    bridgeId: null,
    confirmation: null,
    ...overrides,
  };
}

const SETUP = {
  create_url: "https://api.slack.com/apps?new_app=1&manifest_json=example",
  manifest: { display_information: { name: "Agent Switch" } },
};

function offered(platforms: string[], linkable: string[] = []) {
  return Object.assign([...platforms], { claimable: [], linkable });
}

function renderDialog(initialType: string) {
  const onSuccess = vi.fn();
  const onClose = vi.fn();
  const onLeftStarting = vi.fn();
  render(
    <RegisterMessagingAppDialog
      open
      initialType={initialType}
      onClose={onClose}
      onSuccess={onSuccess}
      onLeftStarting={onLeftStarting}
    />,
  );
  return { onSuccess, onClose, onLeftStarting };
}

function type(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

beforeEach(() => {
  api.fetchBridgeTypes.mockResolvedValue([...TYPES, SIGNAL_TYPE]);
  api.cancelMessagingAppLink.mockResolvedValue(undefined);
  api.fetchInstallablePlatforms.mockResolvedValue(offered(["slack"]));
  api.fetchSlackOwnAppSetup.mockResolvedValue(SETUP);
  api.fetchBridges.mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe("RegisterMessagingAppDialog", () => {
  it("offers Switch's own app in one click first, and your own app behind a link", async () => {
    renderDialog("slack");
    expect(await screen.findByRole("button", { name: "Connect Slack" })).toBeTruthy();
    expect(screen.getByText("Connect with official Switch app")).toBeTruthy();
    expect(screen.queryByText("Slack app setup")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Use your own app instead" }));
    expect(await screen.findByText("Slack app setup")).toBeTruthy();
  });

  it("opens the consent page in a tab opened at the click, and hands over the connection once it appears", async () => {
    const tab = { location: { href: "" }, close: vi.fn() };
    vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    api.fetchBridges
      .mockResolvedValueOnce([{ bridge_id: "old", bridge_type: "slack", display_name: "Old" }])
      .mockResolvedValue([
        { bridge_id: "old", bridge_type: "slack", display_name: "Old" },
        { bridge_id: "new", bridge_type: "slack", display_name: "Slack" },
      ]);
    api.beginAppInstall.mockResolvedValue("https://slack.example/authorize");
    const { onSuccess } = renderDialog("slack");
    fireEvent.click(await screen.findByRole("button", { name: "Connect Slack" }));
    expect(await screen.findByText("Waiting for Slack…")).toBeTruthy();
    expect(window.open).toHaveBeenCalledWith("", "_blank");
    expect(tab.location.href).toBe("https://slack.example/authorize");
    await waitFor(
      () =>
        expect(onSuccess).toHaveBeenCalledWith({
          bridgeId: "new",
          displayName: "Slack",
          directorySearchSupported: true,
        }),
      { timeout: INSTALL_POLL_INTERVAL_MS + 2000 },
    );
  });

  it("starts again with a new install link, since the first one is spent once Slack has answered it", async () => {
    const tabs = [
      { location: { href: "" }, close: vi.fn() },
      { location: { href: "" }, close: vi.fn() },
    ];
    vi.spyOn(window, "open")
      .mockReturnValueOnce(tabs[0] as unknown as Window)
      .mockReturnValueOnce(tabs[1] as unknown as Window);
    api.beginAppInstall
      .mockResolvedValueOnce("https://slack.example/authorize?state=first")
      .mockResolvedValueOnce("https://slack.example/authorize?state=second");
    renderDialog("slack");
    fireEvent.click(await screen.findByRole("button", { name: "Connect Slack" }));
    expect(await screen.findByText("Waiting for Slack…")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Start again" }));
    await waitFor(() => expect(api.beginAppInstall).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(tabs[1].location.href).toBe("https://slack.example/authorize?state=second"));
    expect(await screen.findByText("Waiting for Slack…")).toBeTruthy();
  });

  it("walks Slack's own-app setup: the app comes filled in, and the workspace is read from the pasted tokens", async () => {
    api.fetchInstallablePlatforms.mockResolvedValue(offered([]));
    api.checkSlackTokens.mockResolvedValue({ workspace_id: "T123", workspace_name: "Acme", bot_name: "switch" });
    api.createBridge.mockResolvedValue({
      bridge_id: "b-1",
      display_name: "Slack",
      receives_webhooks: false,
      webhook_url: null,
    });
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const { onSuccess } = renderDialog("slack");

    expect(await screen.findByLabelText("Name")).toHaveProperty("value", "Slack");
    expect(screen.queryByLabelText(/Workspace Id/)).toBeNull();
    const create = await screen.findByRole("button", { name: /Create the Slack app/ });
    await waitFor(() => expect(create).toHaveProperty("disabled", false));
    fireEvent.click(create);
    expect(open).toHaveBeenCalledWith(SETUP.create_url, "_blank", "noopener,noreferrer");

    fireEvent.click(screen.getByRole("button", { name: /Copy the manifest/ }));
    expect(writeText).toHaveBeenCalledWith(JSON.stringify(SETUP.manifest, null, 2));
    expect(await screen.findByRole("button", { name: /Copied/ })).toBeTruthy();

    expect(screen.getByText("Bot Token, App Token are required to connect.")).toBeTruthy();
    type("Bot Token", "xoxb-not-real");
    type("App Token", "xapp-not-real");
    expect(await screen.findByText(/Both tokens work, for the/, {}, { timeout: 3000 })).toBeTruthy();
    expect(api.checkSlackTokens).toHaveBeenCalledWith("xoxb-not-real", "xapp-not-real");

    const connect = screen.getByRole("button", { name: "Connect" });
    await waitFor(() => expect(connect).toHaveProperty("disabled", false));
    await act(async () => fireEvent.click(connect));
    expect(api.createBridge).toHaveBeenCalledWith(
      "slack",
      "Slack",
      { bot_token: "xoxb-not-real", app_token: "xapp-not-real", workspace_id: "T123" },
      true,
      false,
    );
    expect(onSuccess).toHaveBeenCalledWith({ bridgeId: "b-1", displayName: "Slack", directorySearchSupported: true });
  });

  it("names Discord's fields in plain words, asks for its bot token, and links its setup guide", async () => {
    api.fetchInstallablePlatforms.mockResolvedValue(offered([]));
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    renderDialog("discord");

    expect(await screen.findByLabelText("Name")).toHaveProperty("value", "Discord");
    expect(screen.getByLabelText("Bot token")).toBeTruthy();
    expect(screen.getByLabelText("Server ID")).toBeTruthy();
    expect(screen.queryByText(/Guild Id/)).toBeNull();
    expect(screen.getByText("Bot token, Server ID are required to connect.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /How to set up Discord/ }));
    expect(open).toHaveBeenCalledWith(
      "https://docs.switchagents.ai/switch-rooms/deploy/messaging-apps/discord",
      "_blank",
      "noopener,noreferrer",
    );
  });

  it("says a platform that receives webhooks needs a public address, where Switch is at a private one", async () => {
    // jsdom serves the page from localhost, a private address.
    api.fetchBridgeTypes.mockResolvedValue([
      ...TYPES,
      {
        key: "whatsapp",
        config_schema: { type: "object", properties: { access_token: { ...TOKEN, title: "Access Token" } } },
        channel_creation_supported: false,
        docs_slug: null,
        directory_search_supported: false,
        receives_webhooks: true,
      },
    ]);
    api.fetchInstallablePlatforms.mockResolvedValue(offered([]));
    renderDialog("whatsapp");

    const note = await screen.findByRole("note");
    expect(note.textContent).toContain("WhatsApp sends every message to Switch’s own address");
    expect(note.textContent).toContain("needs a public HTTPS address that WhatsApp can reach");
    expect(screen.getByRole("button", { name: "WhatsApp setup guide" })).toBeTruthy();
  });

  it.each([
    [true, null],
    [false, "Set MESSAGING_PUBLIC_URL in Switch’s configuration first"],
  ])("goes by the server when it says whether it has a public address (%s)", async (publicAddress, said) => {
    api.fetchBridgeTypes.mockResolvedValue([
      ...TYPES,
      {
        key: "whatsapp",
        config_schema: { type: "object", properties: { access_token: { ...TOKEN, title: "Access Token" } } },
        channel_creation_supported: false,
        docs_slug: null,
        directory_search_supported: false,
        receives_webhooks: true,
        public_address: publicAddress,
      },
    ]);
    api.fetchInstallablePlatforms.mockResolvedValue(offered([]));
    renderDialog("whatsapp");

    // The dialog's query cache outlives a test, so wait for this test's answer.
    if (said === null) {
      await screen.findByLabelText("Name");
      await waitFor(() => expect(screen.queryByRole("note")).toBeNull());
    } else {
      const note = await screen.findByText(/Switch has none configured/);
      expect(note.textContent).toContain(said);
    }
  });

  it("hands over the address a webhook platform delivers to, with a copy button", async () => {
    api.fetchInstallablePlatforms.mockResolvedValue(offered([]));
    api.createBridge.mockResolvedValue({
      bridge_id: "b-2",
      display_name: "Discord",
      receives_webhooks: true,
      webhook_url: "https://switch.example.com/hooks/b-2",
    });
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const { onSuccess } = renderDialog("discord");

    await screen.findByLabelText("Bot token");
    type("Bot token", "not-a-real-token");
    type("Server ID", "123");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Connect" })));
    expect(await screen.findByDisplayValue("https://switch.example.com/hooks/b-2")).toBeTruthy();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Copy" })));
    expect(writeText).toHaveBeenCalledWith("https://switch.example.com/hooks/b-2");
    expect(onSuccess).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(onSuccess).toHaveBeenCalledWith({ bridgeId: "b-2", displayName: "Discord", directorySearchSupported: true });
  });
});

describe("linking Signal from the phone", () => {
  it("shows the code with the dedicated-number warning and its expiry, and cancels it on close", async () => {
    api.fetchInstallablePlatforms.mockResolvedValue(offered([], ["signal"]));
    const code = started("l-1", 83);
    api.beginMessagingAppLink.mockResolvedValue(code);
    api.fetchMessagingAppLink.mockResolvedValue(
      link({ expiresAt: new Date(Date.now() + code.link.secondsLeft * 1000).toISOString() }),
    );
    const { onClose, onLeftStarting } = renderDialog("signal");

    fireEvent.click(await screen.findByRole("button", { name: "Connect Signal" }));
    const qr = await screen.findByRole("img", { name: "QR code that links Signal" });
    expect(api.beginMessagingAppLink).toHaveBeenCalledWith("signal", { kind: "official" });
    expect(qr.getAttribute("src")).toBe(`data:image/svg+xml;base64,${btoa(QR)}`);
    expect(
      screen.getByText("On the phone with your team’s Switch account: Settings → Linked devices → Link new device."),
    ).toBeTruthy();
    expect(
      screen.getByText(
        /Use a Signal account just for Switch: a spare number, or an account created without a phone number\. Not anyone’s personal Signal\./,
      ),
    ).toBeTruthy();
    expect(screen.getByText(/expires in 1:2\d/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Use your own app instead" })).toBeNull();
    await waitFor(() => expect(api.fetchMessagingAppLink).toHaveBeenCalledWith("signal", "l-1"));

    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
    cleanup();
    expect(api.cancelMessagingAppLink).toHaveBeenCalledWith("signal", "l-1");
    expect(onLeftStarting).not.toHaveBeenCalled();
  });

  it("says when it closed while the linked phone's connection was still starting", async () => {
    api.fetchInstallablePlatforms.mockResolvedValue(offered([], ["signal"]));
    api.beginMessagingAppLink.mockResolvedValue(started("l-1"));
    api.fetchMessagingAppLink.mockResolvedValue(
      link({ status: "linked", account: { number: "+15550100", aci: "aci-1" } }),
    );
    const { onClose, onLeftStarting } = renderDialog("signal");

    fireEvent.click(await screen.findByRole("button", { name: "Connect Signal" }));
    await screen.findByText(/Linked\. Starting the connection/);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
    cleanup();

    expect(onLeftStarting).toHaveBeenCalledTimes(1);
    expect(api.cancelMessagingAppLink).not.toHaveBeenCalled();
  });

  it("waits for the phone to confirm, says messages until then are dropped, and hands over the connection", async () => {
    api.fetchInstallablePlatforms.mockResolvedValue(offered([], ["signal"]));
    api.beginMessagingAppLink.mockResolvedValue(started("l-1"));
    // An account created without a phone number is named by the start of its ACI.
    const linked = { status: "linked", bridgeId: "b-sig", account: { number: null, aci: "3f2a9c1e-7b40-4d2a-9e1f-0a1b2c3d4e5f" } };
    api.fetchMessagingAppLink
      .mockResolvedValueOnce(link({ ...linked, confirmation: { code: "482913", confirmed: false } }))
      .mockResolvedValue(link({ ...linked, confirmation: { code: "482913", confirmed: true } }));
    const { onSuccess } = renderDialog("signal");

    fireEvent.click(await screen.findByRole("button", { name: "Connect Signal" }));
    expect(await screen.findByText("482913")).toBeTruthy();
    expect(screen.getByText(/Note to Self/)).toBeTruthy();
    expect(screen.getByText(/Messages sent before you confirm are not delivered later/)).toBeTruthy();

    const done = await screen.findByRole("button", { name: "Done" }, { timeout: LINK_POLL_INTERVAL_MS + 2000 });
    expect(screen.getByText(/link your own Signal account/)).toBeTruthy();
    expect(document.body.textContent).not.toContain("null");
    fireEvent.click(done);
    expect(onSuccess).toHaveBeenCalledWith({
      bridgeId: "b-sig",
      displayName: "Signal account 3f2a9c1e",
      directorySearchSupported: false,
    });
    cleanup();
    expect(api.cancelMessagingAppLink).not.toHaveBeenCalled();
  });

  it("says another link is under way, and when to try again", async () => {
    api.fetchInstallablePlatforms.mockResolvedValue(offered([], ["signal"]));
    api.beginMessagingAppLink.mockResolvedValue({
      kind: "busy",
      message: "Another Signal link is waiting for its scan in this workspace.",
      retryAfterSeconds: 42,
    });
    renderDialog("signal");

    fireEvent.click(await screen.findByRole("button", { name: "Connect Signal" }));
    expect(await screen.findByText("Another Signal link is waiting for its scan in this workspace.")).toBeTruthy();
    expect(screen.getByText(/You can get a new code in 0:4\d\./)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Connect Signal" })).toHaveProperty("disabled", true);
  });

  it("checks the workspace's own daemon, then connects one of its accounts", async () => {
    api.fetchInstallablePlatforms.mockResolvedValue(offered([]));
    api.checkSignalDaemon.mockResolvedValue({
      version: "0.14.11",
      accounts: [
        { number: "+15550100", aci: "aci-1" },
        { number: null, aci: "3f2a9c1e-7b40-4d2a-9e1f-0a1b2c3d4e5f" },
      ],
    });
    api.createBridge.mockResolvedValue({
      bridge_id: "b-own",
      display_name: "Signal",
      receives_webhooks: false,
      webhook_url: null,
    });
    const { onSuccess } = renderDialog("signal");

    expect(await screen.findByText("Signal daemon setup")).toBeTruthy();
    expect(screen.getByLabelText("Daemon secret")).toHaveProperty("type", "password");
    type("Daemon address", "https://signal.example.com");
    type("Daemon secret", "not-a-real-secret");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(/signal-cli 0.14.11 answered, with 2 accounts/)).toBeTruthy();
    expect(api.checkSignalDaemon).toHaveBeenCalledWith({
      daemonUrl: "https://signal.example.com",
      daemonSecret: "not-a-real-secret",
    });

    const connect = screen.getByRole("button", { name: "Connect" });
    expect(connect).toHaveProperty("disabled", true);
    expect(screen.getByRole("radio", { name: "+15550100" })).toBeTruthy();
    expect(screen.queryByText(/null/)).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "Signal account 3f2a9c1e" }));
    await waitFor(() => expect(connect).toHaveProperty("disabled", false));
    await act(async () => fireEvent.click(connect));
    expect(api.createBridge).toHaveBeenCalledWith(
      "signal",
      "Signal",
      { daemon_url: "https://signal.example.com", daemon_secret: "not-a-real-secret", account: "3f2a9c1e-7b40-4d2a-9e1f-0a1b2c3d4e5f" },
      false,
      false,
    );
    expect(onSuccess).toHaveBeenCalledWith({ bridgeId: "b-own", displayName: "Signal", directorySearchSupported: false });
  });

  it("says in plain words why the daemon was refused", async () => {
    api.fetchInstallablePlatforms.mockResolvedValue(offered([]));
    api.checkSignalDaemon.mockRejectedValue(
      new api.ApiError(422, "x", "The daemon runs signal-cli 0.13.2; Switch needs 0.14.11 or later."),
    );
    renderDialog("signal");

    await screen.findByText("Signal daemon setup");
    type("Daemon address", "https://signal.example.com");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText("The daemon runs signal-cli 0.13.2; Switch needs 0.14.11 or later.")).toBeTruthy();
    expect(screen.queryByRole("radio")).toBeNull();
  });

  it("links a new phone to the workspace's own daemon and fills in its account", async () => {
    api.fetchInstallablePlatforms.mockResolvedValue(offered([]));
    api.checkSignalDaemon.mockResolvedValue({ version: "0.14.11", accounts: [] });
    api.beginMessagingAppLink.mockResolvedValue(started("l-own"));
    api.fetchMessagingAppLink.mockResolvedValue(
      link({ id: "l-own", status: "linked", account: { number: "+15550199", aci: "aci-new" } }),
    );
    api.createBridge.mockResolvedValue({
      bridge_id: "b-own",
      display_name: "Signal",
      receives_webhooks: false,
      webhook_url: null,
    });
    renderDialog("signal");

    await screen.findByText("Signal daemon setup");
    type("Daemon address", "https://signal.example.com");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    fireEvent.click(await screen.findByRole("radio", { name: "Link a new phone" }));
    fireEvent.click(screen.getByRole("button", { name: "Show the code" }));

    expect(await screen.findByRole("radio", { name: "+15550199" })).toBeTruthy();
    expect(api.beginMessagingAppLink).toHaveBeenCalledWith("signal", {
      kind: "own-daemon",
      daemon: { daemonUrl: "https://signal.example.com", daemonSecret: null },
    });
    const connect = screen.getByRole("button", { name: "Connect" });
    await waitFor(() => expect(connect).toHaveProperty("disabled", false));
    await act(async () => fireEvent.click(connect));
    expect(api.createBridge).toHaveBeenCalledWith(
      "signal",
      "Signal",
      { daemon_url: "https://signal.example.com", account: "aci-new" },
      false,
      false,
    );
  });
});
