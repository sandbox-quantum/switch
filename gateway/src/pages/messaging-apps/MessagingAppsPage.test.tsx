import { STARTING_REREAD_GAP_MS, STARTING_REREADS } from "@switch-console/chat-ui/model/device-link";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../data/api";
import type { BridgeDetail, InstalledApp } from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { ALL_OFF } from "../../data/featureFlags";
import * as hooks from "../../data/hooks";
import type { UseQueryResult } from "../../data/hooks";
import { bridgeDetail, linkedIdentity, pendingIdentity } from "../collaborations/testFixtures";
import MessagingAppsPage, { NEW_APP_READ_GAP_MS, NEW_APP_READS } from "./MessagingAppsPage";

/** The order the table opens in. */
const openingOrder = vi.hoisted(() => ({ current: undefined as unknown }));
vi.mock("../../components/DataTable", async () => {
  const fake = await import("../../test/FakeDataTable");
  return {
    ...fake,
    default: (props: Parameters<typeof fake.default>[0] & { initialSort?: unknown }) => {
      openingOrder.current = props.initialSort;
      return fake.default(props);
    },
    TableEmptyState: ({ title }: { title: string }) => <div>{title}</div>,
  };
});

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

/** Whether the connect dialog stands in for a link whose connection is still
 * starting, which reports leaving as it goes away, as the real panel does. */
const startingInDialog = vi.hoisted(() => ({ current: false }));

/** Stands in for the connect dialog: each button is an app it reports added,
 * by install or by details entered, which reach the page the same way. */
vi.mock("../collaborations/RegisterMessagingAppDialog", async () => {
  const { useEffect, useRef } = await import("react");
  const StillStarting = ({ onLeftStarting }: { onLeftStarting: () => void }) => {
    const latest = useRef(onLeftStarting);
    latest.current = onLeftStarting;
    useEffect(() => () => latest.current(), []);
    return <p>Linked. Starting the connection</p>;
  };
  return { default: ({
    open,
    initialType,
    onSuccess,
    onClose,
    onLeftStarting,
  }: {
    open: boolean;
    initialType: string;
    onSuccess: (app: unknown) => void;
    onClose: () => void;
    onLeftStarting: () => void;
  }) =>
    open ? (
      <div>
        <p>Connect dialog on {initialType || "any app"}</p>
        {startingInDialog.current && <StillStarting onLeftStarting={onLeftStarting} />}
        <button
          onClick={() => {
            onSuccess({ bridgeId: "b-new", displayName: "New Slack", directorySearchSupported: true });
            onClose();
          }}
        >
          Report Slack added
        </button>
        <button
          onClick={() => {
            onSuccess({ bridgeId: "b-new", displayName: "New Telegram", directorySearchSupported: false });
            onClose();
          }}
        >
          Report Telegram added
        </button>
        <button onClick={onClose}>Close the connect dialog</button>
        <button
          onClick={() => {
            onClose();
            onLeftStarting();
          }}
        >
          Close while the connection starts
        </button>
      </div>
    ) : null,
  };
});

vi.mock("../../data/hooks", () => ({
  useBridges: vi.fn(),
  useBridgeTypes: vi.fn(),
  useInstallablePlatforms: vi.fn(),
  useInstalledApps: vi.fn(),
}));

vi.mock("../../data/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../data/api")>()),
  updateBridge: vi.fn(),
  deleteBridge: vi.fn(),
  restartBridge: vi.fn(),
  disconnectApp: vi.fn(),
  beginAppInstall: vi.fn(),
  fetchUnconfirmedLinks: vi.fn(),
  requireLinkConfirmation: vi.fn(),
  fetchMyIdentities: vi.fn(),
  fetchMyPendingIdentities: vi.fn(),
  fetchBridges: vi.fn(),
  fetchTeamPlacements: vi.fn(),
  beginMessagingAppLink: vi.fn(),
  fetchMessagingAppLink: vi.fn(),
  cancelMessagingAppLink: vi.fn(),
}));

function signIn(isAdmin: boolean, standsHere = true) {
  const workspace = {
    id: "t1",
    slug: "acme",
    name: "Acme",
    role: isAdmin ? "admin" : "member",
    organization_role: null,
    organization_id: null,
  };
  vi.mocked(useAuth).mockReturnValue({
    session: {
      user: { id: "u-ada", name: "ada", email: "ada@example.com", is_operator: false },
      tenant: workspace,
      tenants: standsHere ? [workspace] : [],
    },
    user: { id: "u-ada", name: "ada", email: "ada@example.com", is_operator: false },
    capabilities: {
      isOperator: false,
      administersWorkspace: isAdmin,
      administersOrganization: false,
      inOrganization: false,
      canDeleteWorkspace: false,
      canManageDataProtection: false,
      membersFromDirectory: false,
      canManageConnectorApps: false,
      features: ALL_OFF,
    },
  } as unknown as ReturnType<typeof useAuth>);
}

function queryResult<T>(data: T | null, error: string | null = null): UseQueryResult<T> {
  return { data, loading: false, error, refetch: vi.fn() };
}

function install(overrides: Partial<InstalledApp> = {}): InstalledApp {
  return {
    id: "i1",
    platform: "discord",
    external_workspace_id: "1234567890",
    name: "Final bug bash",
    status: "active",
    scopes: "bot",
    bridge_id: "b1",
    installed_at: "2026-12-03",
    ended_at: null,
    can_disconnect: true,
    ...overrides,
  };
}

function setup({
  isAdmin = true,
  standsHere = true,
  bridges = [bridgeDetail()],
  installs = [],
}: { isAdmin?: boolean; standsHere?: boolean; bridges?: BridgeDetail[]; installs?: InstalledApp[] } = {}) {
  signIn(isAdmin, standsHere);
  vi.mocked(hooks.useBridges).mockReturnValue(
    queryResult(isAdmin ? bridges : bridges.map((b) => ({ ...b, can_manage: false, can_delete: false }))),
  );
  vi.mocked(hooks.useBridgeTypes).mockReturnValue(queryResult([]));
  vi.mocked(hooks.useInstallablePlatforms).mockReturnValue(
    queryResult(Object.assign([] as string[], { claimable: [] })),
  );
  vi.mocked(hooks.useInstalledApps).mockReturnValue(queryResult(installs));
}

const openMenu = (name: string) => fireEvent.click(screen.getByRole("button", { name: `Actions for ${name}` }));

describe("MessagingAppsPage", () => {
  beforeEach(() => {
    vi.mocked(api.fetchMyIdentities).mockResolvedValue([]);
    vi.mocked(api.fetchMyPendingIdentities).mockResolvedValue([]);
    vi.mocked(api.fetchUnconfirmedLinks).mockResolvedValue([]);
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("gives an admin the workspace's apps and their own accounts", async () => {
    setup({ bridges: [bridgeDetail({ display_name: "Acme Slack", bridge_type: "slack" })] });
    render(<MessagingAppsPage />);

    expect(screen.getByRole("heading", { name: "Connected to Acme" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add messaging app" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Your accounts" })).toBeTruthy();
    expect(await screen.findByText("Slack · Acme Slack")).toBeTruthy();
  });

  it("opens the apps busiest first, with the arrow on Rooms", () => {
    setup({ bridges: [bridgeDetail({ display_name: "Acme Slack", bridge_type: "slack" })] });
    render(<MessagingAppsPage />);

    expect(openingOrder.current).toEqual({ field: "room_count", sort: "desc" });
  });

  it("gives a member only their own accounts, with no copy of the workspace's settings", async () => {
    setup({ isAdmin: false, bridges: [bridgeDetail({ display_name: "Acme Slack", bridge_type: "slack" })] });
    render(<MessagingAppsPage />);

    expect(screen.getByText("The messaging apps available to people in Acme. Admins control which messaging apps are enabled and members link their own accounts.")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Connected to Acme" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add messaging app" })).toBeNull();
    expect(screen.queryByRole("switch")).toBeNull();
    expect(await screen.findByText("Slack · Acme Slack")).toBeTruthy();
    expect(api.fetchUnconfirmedLinks).not.toHaveBeenCalled();
  });

  it("says when a switch is refused", async () => {
    setup({ bridges: [bridgeDetail({ display_name: "Acme Corp" })] });
    vi.mocked(api.updateBridge).mockRejectedValue(new Error("Only an admin may change this."));
    render(<MessagingAppsPage />);

    fireEvent.click(screen.getByRole("switch", { name: "Channel creation for Acme Corp" }));

    expect(await screen.findByText("Only an admin may change this.")).toBeTruthy();
    expect(api.updateBridge).toHaveBeenCalledWith("b1", { channel_creation_enabled: true });
  });

  it("says the apps could not be loaded instead of claiming there are none", () => {
    setup();
    vi.mocked(hooks.useBridges).mockReturnValue(queryResult<BridgeDetail[]>(null, "Failed to fetch data"));
    render(<MessagingAppsPage />);

    expect(screen.getByText(/Could not load the messaging apps/)).toBeTruthy();
    expect(screen.queryByText("No messaging apps yet")).toBeNull();
  });

  it("keeps a row's actions in its menu, each only where it applies", () => {
    setup({
      bridges: [
        bridgeDetail({
          display_name: "Acme Teams",
          team_placement_supported: true,
          install_links: [{ key: "k", label: "Add", description: "", url: "https://example.com" }],
          home_url: "https://teams.example.com",
        }),
      ],
    });
    render(<MessagingAppsPage />);

    openMenu("Acme Teams");
    const menu = screen.getByRole("menu");
    expect(within(menu).getByText("Manage Microsoft Teams…")).toBeTruthy();
    expect(within(menu).getByText("Add to a chat…")).toBeTruthy();
    expect(within(menu).getByText("Open in Microsoft Teams")).toBeTruthy();
    expect(within(menu).getByText("Delete…")).toBeTruthy();
    expect(within(menu).queryByText("Copy webhook address")).toBeNull();
  });

  it("says why the webhook address can't be copied when Switch has none to give", () => {
    setup({ bridges: [bridgeDetail({ display_name: "Acme Teams", receives_webhooks: true, webhook_url: null })] });
    render(<MessagingAppsPage />);

    openMenu("Acme Teams");
    expect(screen.getByText(/Switch's configuration has none. Set MESSAGING_PUBLIC_URL./)).toBeTruthy();
  });

  it("copies the webhook address", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    setup({
      bridges: [
        bridgeDetail({
          display_name: "Acme Teams",
          receives_webhooks: true,
          webhook_url: "https://switch.example.com/messaging/bridges/b1/events",
        }),
      ],
    });
    render(<MessagingAppsPage />);

    openMenu("Acme Teams");
    await act(async () => fireEvent.click(screen.getByText("Copy webhook address")));

    expect(writeText).toHaveBeenCalledWith("https://switch.example.com/messaging/bridges/b1/events");
    expect(await screen.findByText("Copied the webhook address for Acme Teams.")).toBeTruthy();
  });

  it("requires confirmation for exactly the older links the admin was shown", async () => {
    const older = {
      id: "acct-9",
      external_user_id: "U9",
      external_username: "bob",
      user_id: "u-bob",
      user_name: "Bob",
    };
    vi.mocked(api.fetchUnconfirmedLinks).mockResolvedValue([older]);
    vi.mocked(api.requireLinkConfirmation).mockResolvedValue(1);
    setup({ bridges: [bridgeDetail({ display_name: "Acme Slack" })] });
    render(<MessagingAppsPage />);

    await waitFor(() => expect(api.fetchUnconfirmedLinks).toHaveBeenCalledWith("b1"));
    openMenu("Acme Slack");
    fireEvent.click(await screen.findByText("Require confirmation for older links (1)…"));
    // Read again on opening, so the admin agrees to the list as it is now.
    const dialog = await screen.findByRole("dialog", { name: "Require confirmation for older links?" });
    expect(api.fetchUnconfirmedLinks).toHaveBeenCalledTimes(2);
    expect(within(dialog).getByText("Bob as @bob")).toBeTruthy();
    await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Require confirmation" })));

    expect(api.requireLinkConfirmation).toHaveBeenCalledWith("b1", [older]);
    expect(await screen.findByText("1 link now needs confirming.")).toBeTruthy();
  });

  it("says why older links could not be counted rather than hiding the action", async () => {
    vi.mocked(api.fetchUnconfirmedLinks).mockRejectedValue(new Error("Bridge not found"));
    setup({ bridges: [bridgeDetail({ display_name: "Acme Slack" })] });
    render(<MessagingAppsPage />);

    await waitFor(() => expect(api.fetchUnconfirmedLinks).toHaveBeenCalled());
    openMenu("Acme Slack");
    expect(await screen.findByText("Could not check for older links: Bridge not found")).toBeTruthy();
  });

  it("marks the default app and shows a needs-attention banner", () => {
    setup({
      bridges: [
        bridgeDetail({ display_name: "Acme Teams", is_default: true, attention: "The app was blocked by your admin." }),
      ],
    });
    render(<MessagingAppsPage />);

    expect(screen.getByText("Default")).toBeTruthy();
    expect(screen.getByText("The app was blocked by your admin.")).toBeTruthy();
  });

  it("lists the admin's own linked account below the table", async () => {
    vi.mocked(api.fetchMyIdentities).mockResolvedValue([linkedIdentity({ bridge_id: "b1", external_username: "ada" })]);
    setup({ bridges: [bridgeDetail({ display_name: "Acme Slack", bridge_type: "slack" })] });
    render(<MessagingAppsPage />);

    expect(await screen.findByText(/@ada · linked/)).toBeTruthy();
  });

  it("deletes an app after asking, and keeps the dialog open with Switch's refusal", async () => {
    vi.mocked(api.deleteBridge)
      .mockRejectedValueOnce(new Error("Disconnect the app instead."))
      .mockResolvedValue({ ok: true });
    setup({ bridges: [bridgeDetail({ display_name: "Acme Slack", bridge_type: "slack" })] });
    render(<MessagingAppsPage />);

    openMenu("Acme Slack");
    fireEvent.click(screen.getByText("Delete…"));
    const dialog = screen.getByRole("dialog", { name: "Delete messaging app" });
    await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Delete" })));
    expect(within(dialog).getByText("Disconnect the app instead.")).toBeTruthy();

    await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Delete" })));
    expect(api.deleteBridge).toHaveBeenLastCalledWith("b1");
  });

  it("offers Disconnect in place of Delete for an app an installed app created, and disconnects its install", async () => {
    vi.mocked(api.disconnectApp).mockResolvedValue({
      ...install({ status: "disconnected", ended_at: "2026-12-04" }),
      left_behind: null,
    });
    setup({
      bridges: [bridgeDetail({ display_name: "Final bug bash", bridge_type: "discord" })],
      installs: [install()],
    });
    render(<MessagingAppsPage />);

    openMenu("Final bug bash");
    const menu = screen.getByRole("menu");
    expect(within(menu).queryByText("Delete…")).toBeNull();
    fireEvent.click(within(menu).getByText("Disconnect…"));

    const dialog = screen.getByRole("dialog", { name: "Disconnect the app" });
    expect(within(dialog).getByText(/The bot stays in the Discord server until you remove it there/)).toBeTruthy();
    await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Disconnect" })));

    expect(api.disconnectApp).toHaveBeenCalledWith("i1");
    expect(api.deleteBridge).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Disconnect the app" })).toBeNull());
  });

  it("names each install when more than one created the app", () => {
    setup({
      bridges: [bridgeDetail({ display_name: "Acme Slack", bridge_type: "slack" })],
      installs: [
        install({ id: "i1", platform: "slack", name: "Acme" }),
        install({ id: "i2", platform: "slack", name: null, external_workspace_id: "T999" }),
      ],
    });
    render(<MessagingAppsPage />);

    openMenu("Acme Slack");
    const menu = screen.getByRole("menu");
    expect(within(menu).getByText("Disconnect Acme…")).toBeTruthy();
    expect(within(menu).getByText("Disconnect T999…")).toBeTruthy();
    expect(within(menu).queryByText("Delete…")).toBeNull();
  });

  it("keeps Delete where no live install created the app, and for a Telegram app whose chats it disconnects", () => {
    setup({
      bridges: [
        bridgeDetail({ bridge_id: "b1", display_name: "Old Discord", bridge_type: "discord" }),
        bridgeDetail({ bridge_id: "b2", display_name: "Our Telegram", bridge_type: "telegram" }),
      ],
      installs: [
        install({ id: "i1", bridge_id: "b1", status: "disconnected", ended_at: "2026-12-01" }),
        install({ id: "i2", bridge_id: "b2", platform: "telegram", name: "Ops chat" }),
      ],
    });
    render(<MessagingAppsPage />);

    openMenu("Old Discord");
    expect(within(screen.getByRole("menu")).getByText("Delete…")).toBeTruthy();
    expect(within(screen.getByRole("menu")).queryByText("Disconnect…")).toBeNull();
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });

    openMenu("Our Telegram");
    expect(within(screen.getByRole("menu")).getByText("Delete…")).toBeTruthy();
    expect(within(screen.getByRole("menu")).queryByText("Disconnect…")).toBeNull();
  });

  it("lets an admin restart an app, and says when it worked", async () => {
    vi.mocked(api.restartBridge).mockResolvedValue(bridgeDetail({ display_name: "Acme Slack" }));
    setup({ bridges: [bridgeDetail({ display_name: "Acme Slack", bridge_type: "slack" })] });
    render(<MessagingAppsPage />);

    openMenu("Acme Slack");
    await act(async () => fireEvent.click(within(screen.getByRole("menu")).getByText("Restart")));

    expect(api.restartBridge).toHaveBeenCalledWith("b1");
    expect(await screen.findByText("Restarted Acme Slack.")).toBeTruthy();
  });

  it("says why a restart failed", async () => {
    vi.mocked(api.restartBridge).mockRejectedValue(new Error("The bot token was revoked."));
    setup({ bridges: [bridgeDetail({ display_name: "Acme Slack", bridge_type: "slack" })] });
    render(<MessagingAppsPage />);

    openMenu("Acme Slack");
    await act(async () => fireEvent.click(within(screen.getByRole("menu")).getByText("Restart")));

    expect(await screen.findByText("Could not restart Acme Slack: The bot token was revoked.")).toBeTruthy();
  });

  it("does not offer a restart to someone who cannot manage the app", () => {
    setup({ isAdmin: false, bridges: [bridgeDetail({ display_name: "Acme Slack", bridge_type: "slack" })] });
    render(<MessagingAppsPage />);

    const actions = screen.queryByRole("button", { name: "Actions for Acme Slack" });
    if (actions === null) return;
    fireEvent.click(actions);
    expect(within(screen.getByRole("menu")).queryByText("Restart")).toBeNull();
  });

  describe("a Teams app Switch is in no team on", () => {
    const NO_TEAM = "No default team is set for this Teams messaging app.";
    const teamless = (overrides: Partial<BridgeDetail> = {}) =>
      bridgeDetail({
        display_name: "Acme Teams",
        team_placement_supported: true,
        channel_creation_enabled: true,
        channel_creation_blocker: NO_TEAM,
        ...overrides,
      });

    it("says why channels can't be made, and opens Manage Microsoft Teams from it", async () => {
      vi.mocked(api.fetchTeamPlacements).mockResolvedValue({
        teams: [],
        default_team_id: null,
        in_catalog: true,
        catalog_problem: null,
      });
      setup({ bridges: [teamless()] });
      render(<MessagingAppsPage />);

      expect(screen.getByText(NO_TEAM)).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "Manage Microsoft Teams…" }));

      expect(await screen.findByText("Microsoft Teams: Acme Teams")).toBeTruthy();
      expect(api.fetchTeamPlacements).toHaveBeenCalledWith("b1");
    });

    it("gives the reason alone where the app can't be changed from here", () => {
      setup({ bridges: [teamless({ can_manage: false })] });
      render(<MessagingAppsPage />);

      expect(screen.getByText(NO_TEAM)).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Manage Microsoft Teams…" })).toBeNull();
    });

    it("says nothing once there is a default team, or where channel creation is off", () => {
      setup({
        bridges: [
          teamless({ bridge_id: "b1", channel_creation_blocker: null }),
          teamless({ bridge_id: "b2", display_name: "Other Teams", channel_creation_enabled: false }),
        ],
      });
      render(<MessagingAppsPage />);

      expect(screen.queryByText(NO_TEAM)).toBeNull();
    });
  });

  it("starts approving again from the needs-attention banner, in a tab of its own", async () => {
    vi.mocked(api.beginAppInstall).mockResolvedValue("https://login.example.com/consent");
    const tab = { location: { href: "" }, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    setup({
      bridges: [
        bridgeDetail({ display_name: "Acme Teams", team_placement_supported: true, attention: "Approval was withdrawn." }),
      ],
    });
    vi.mocked(hooks.useInstallablePlatforms).mockReturnValue(
      queryResult(Object.assign(["teams"], { claimable: [] })),
    );
    render(<MessagingAppsPage />);

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Approve again" })));

    expect(api.beginAppInstall).toHaveBeenCalledWith("teams");
    expect(open).toHaveBeenCalledWith("", "_blank");
    expect(tab.location.href).toBe("https://login.example.com/consent");
    open.mockRestore();
  });

  it("offers Link again where the server says a new link resolves it, opening the connect dialog on Signal", async () => {
    setup({
      bridges: [
        bridgeDetail({
          bridge_type: "signal",
          display_name: "+15550100",
          attention: "Link this Signal account again.",
          attention_action: "link_again",
        }),
      ],
    });
    render(<MessagingAppsPage />);

    expect(screen.queryByRole("button", { name: "Approve again" })).toBeNull();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Link again" })));

    expect(screen.getByText("Connect dialog on signal")).toBeTruthy();
  });

  it("links an own-daemon connection again in place rather than opening the connect dialog", async () => {
    setup({
      bridges: [
        bridgeDetail({
          bridge_type: "signal",
          display_name: "+15550100",
          attention: "Your daemon no longer has this account. Link it again.",
          attention_action: "link_again_own_daemon",
        }),
      ],
    });
    render(<MessagingAppsPage />);

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Link again" })));

    expect(await screen.findByRole("heading", { name: "Link +15550100 again" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Show a code" })).toBeTruthy();
    expect(screen.queryByText(/Connect dialog on/)).toBeNull();
  });

  it("reads the apps again however the connect dialog closes, as a linked phone makes its app at the scan", async () => {
    setup();
    render(<MessagingAppsPage />);
    const { refetch } = vi.mocked(hooks.useBridges).mock.results.at(-1)!.value as UseQueryResult<BridgeDetail[]>;

    fireEvent.click(screen.getByRole("button", { name: "Add messaging app" }));
    expect(refetch).not.toHaveBeenCalled();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close the connect dialog" })));

    expect(screen.queryByText(/Connect dialog on/)).toBeNull();
    expect(refetch).toHaveBeenCalled();
  });

  it("reads the apps again however Link again's connect dialog closes", async () => {
    setup({
      bridges: [
        bridgeDetail({
          bridge_type: "signal",
          display_name: "+15550100",
          attention: "Link this Signal account again.",
          attention_action: "link_again",
        }),
      ],
    });
    render(<MessagingAppsPage />);
    const { refetch } = vi.mocked(hooks.useBridges).mock.results.at(-1)!.value as UseQueryResult<BridgeDetail[]>;

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Link again" })));
    expect(refetch).not.toHaveBeenCalled();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close the connect dialog" })));

    expect(screen.queryByText(/Connect dialog on/)).toBeNull();
    expect(refetch).toHaveBeenCalled();
  });

  it("reads the apps again when an own-daemon link again is closed before Done", async () => {
    setup({
      bridges: [
        bridgeDetail({
          bridge_type: "signal",
          display_name: "+15550100",
          attention: "Your daemon no longer has this account. Link it again.",
          attention_action: "link_again_own_daemon",
        }),
      ],
    });
    render(<MessagingAppsPage />);
    const { refetch } = vi.mocked(hooks.useBridges).mock.results.at(-1)!.value as UseQueryResult<BridgeDetail[]>;

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Link again" })));
    await screen.findByRole("heading", { name: "Link +15550100 again" });
    expect(refetch).not.toHaveBeenCalled();
    // The footer's Close, not the corner's.
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Close" }).at(-1)!));

    expect(refetch).toHaveBeenCalled();
  });

  describe("closed while a linked phone's connection is still starting", () => {
    // The dialog says the connection shows here once it starts, so the page
    // keeps reading for about a minute rather than once.
    const minute = STARTING_REREAD_GAP_MS * STARTING_REREADS;
    const signalAttention = (attention_action: BridgeDetail["attention_action"]) =>
      bridgeDetail({
        bridge_type: "signal",
        display_name: "+15550100",
        attention: "Link this Signal account again.",
        attention_action,
      });

    beforeEach(() => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it("keeps reading the apps for about a minute after the connect dialog", async () => {
      setup();
      render(<MessagingAppsPage />);
      const { refetch } = vi.mocked(hooks.useBridges).mock.results.at(-1)!.value as UseQueryResult<BridgeDetail[]>;

      fireEvent.click(screen.getByRole("button", { name: "Add messaging app" }));
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close while the connection starts" })));
      expect(refetch).toHaveBeenCalledTimes(1);

      await act(async () => vi.advanceTimersByTime(minute));
      expect(refetch).toHaveBeenCalledTimes(1 + STARTING_REREADS);
      await act(async () => vi.advanceTimersByTime(minute));
      expect(refetch).toHaveBeenCalledTimes(1 + STARTING_REREADS);
    });

    it("keeps reading the apps for about a minute after Link again's connect dialog", async () => {
      setup({ bridges: [signalAttention("link_again")] });
      render(<MessagingAppsPage />);
      const { refetch } = vi.mocked(hooks.useBridges).mock.results.at(-1)!.value as UseQueryResult<BridgeDetail[]>;

      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Link again" })));
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close while the connection starts" })));
      await act(async () => vi.advanceTimersByTime(minute));

      expect(refetch).toHaveBeenCalledTimes(1 + STARTING_REREADS);
    });

    it("keeps reading the apps for about a minute after an own-daemon link again", async () => {
      vi.mocked(api.beginMessagingAppLink).mockResolvedValue({
        kind: "started",
        link: { id: "l-1", qrSvg: '<svg xmlns="http://www.w3.org/2000/svg"/>', secondsLeft: 90 },
      });
      vi.mocked(api.fetchMessagingAppLink).mockResolvedValue({
        id: "l-1",
        status: "linked",
        expiresAt: new Date(Date.now() + 90_000).toISOString(),
        error: null,
        account: { number: "+15550100", aci: "aci-1" },
        bridgeId: null,
        confirmation: null,
      });
      setup({ bridges: [signalAttention("link_again_own_daemon")] });
      render(<MessagingAppsPage />);
      const { refetch } = vi.mocked(hooks.useBridges).mock.results.at(-1)!.value as UseQueryResult<BridgeDetail[]>;

      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Link again" })));
      await act(async () => fireEvent.click(await screen.findByRole("button", { name: "Show a code" })));
      await screen.findByText(/Linked\. Restarting the connection/);
      await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Close" }).at(-1)!));
      expect(refetch).toHaveBeenCalledTimes(1);

      await act(async () => vi.advanceTimersByTime(minute));
      expect(refetch).toHaveBeenCalledTimes(1 + STARTING_REREADS);
    });

    it("stops reading when the page goes away", async () => {
      setup();
      const { unmount } = render(<MessagingAppsPage />);
      const { refetch } = vi.mocked(hooks.useBridges).mock.results.at(-1)!.value as UseQueryResult<BridgeDetail[]>;
      fireEvent.click(screen.getByRole("button", { name: "Add messaging app" }));
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close while the connection starts" })));
      await act(async () => vi.advanceTimersByTime(STARTING_REREAD_GAP_MS));
      expect(refetch).toHaveBeenCalledTimes(2);

      unmount();
      vi.advanceTimersByTime(minute);

      expect(refetch).toHaveBeenCalledTimes(2);
    });

    it("does not start reading when the page goes away with the dialog still starting", async () => {
      // The dialog's own cleanup runs after the page's, so it reports leaving
      // to a page that is already gone.
      startingInDialog.current = true;
      try {
        setup();
        const { unmount } = render(<MessagingAppsPage />);
        const { refetch } = vi.mocked(hooks.useBridges).mock.results.at(-1)!.value as UseQueryResult<BridgeDetail[]>;
        fireEvent.click(screen.getByRole("button", { name: "Add messaging app" }));
        expect(screen.getByText("Linked. Starting the connection")).toBeTruthy();

        unmount();
        vi.advanceTimersByTime(minute);

        expect(refetch).not.toHaveBeenCalled();
      } finally {
        startingInDialog.current = false;
      }
    });
  });

  it("does not offer Link again for an attention a new link would not resolve", () => {
    setup({
      bridges: [
        bridgeDetail({
          bridge_type: "signal",
          display_name: "+15550100",
          attention: "Send 123456 to Note to Self.",
          attention_action: null,
        }),
      ],
      installs: [install({ platform: "signal", bridge_id: "b1" })],
    });
    vi.mocked(hooks.useInstallablePlatforms).mockReturnValue(
      queryResult(Object.assign([] as string[], { claimable: [], linkable: ["signal"] })),
    );
    render(<MessagingAppsPage />);

    expect(screen.getByText(/Send 123456 to Note to Self\./)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Link again" })).toBeNull();
  });

  it("does not offer Link again to someone who may not manage the app", () => {
    setup({
      bridges: [
        bridgeDetail({
          bridge_type: "signal",
          display_name: "+15550100",
          attention: "Link this Signal account again.",
          attention_action: "link_again",
          can_manage: false,
        }),
      ],
    });
    render(<MessagingAppsPage />);

    expect(screen.queryByRole("button", { name: "Link again" })).toBeNull();
  });

  it("says why channel creation is off where the platform has none, where a keyboard reaches it", () => {
    setup({ bridges: [bridgeDetail({ display_name: "Our Telegram", bridge_type: "telegram", channel_creation_supported: false })] });
    render(<MessagingAppsPage />);

    expect(screen.getByRole("button", { name: "Why channel creation is off for Our Telegram" })).toBeTruthy();
  });

  it("says when the apps could not be refreshed, rather than looking current", () => {
    setup({ bridges: [bridgeDetail({ display_name: "Acme Slack" })] });
    vi.mocked(hooks.useBridges).mockReturnValue(
      queryResult([bridgeDetail({ display_name: "Acme Slack" })], "Failed to fetch data"),
    );
    render(<MessagingAppsPage />);

    expect(screen.getByText(/Couldn't refresh the messaging apps/)).toBeTruthy();
    expect(screen.getAllByText("Acme Slack").length).toBeGreaterThan(0);
  });

  it("offers the platform operator no linking in a workspace they entered without belonging to it", async () => {
    setup({ standsHere: false, bridges: [bridgeDetail({ display_name: "Acme Slack" })] });
    render(<MessagingAppsPage />);

    expect(await screen.findByText(/You're here as the platform operator/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Link account in/ })).toBeNull();
  });

  it("reads your accounts again now and then while one waits to be confirmed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(api.fetchMyPendingIdentities).mockResolvedValue([pendingIdentity({ bridge_id: "b1" })]);
    setup({ isAdmin: false, bridges: [bridgeDetail({ display_name: "Acme Slack", bridge_type: "slack" })] });
    render(<MessagingAppsPage />);
    await screen.findByText(/Waiting for confirmation/);
    const before = vi.mocked(api.fetchMyIdentities).mock.calls.length;

    await act(async () => vi.advanceTimersByTime(10_100));

    expect(vi.mocked(api.fetchMyIdentities).mock.calls.length).toBeGreaterThan(before);
    vi.useRealTimers();
  });

  describe("after adding an app", () => {
    const added = bridgeDetail({ bridge_id: "b-new", bridge_type: "slack", display_name: "New Slack" });

    const add = async (which: string) => {
      fireEvent.click(screen.getByRole("button", { name: "Add messaging app" }));
      await act(async () => fireEvent.click(screen.getByRole("button", { name: which })));
    };

    it("goes straight on to linking your account there", async () => {
      vi.mocked(api.fetchBridges).mockResolvedValue([bridgeDetail(), added]);
      setup();
      render(<MessagingAppsPage />);

      await add("Report Slack added");

      expect(await screen.findByRole("dialog", { name: "Link your Slack account" })).toBeTruthy();
      expect(vi.mocked(hooks.useBridges).mock.results.at(-1)?.value.refetch).toHaveBeenCalled();
    });

    it("offers no linking where the app has no directory to search", async () => {
      setup();
      render(<MessagingAppsPage />);

      await add("Report Telegram added");

      expect(api.fetchBridges).not.toHaveBeenCalled();
      expect(screen.queryByRole("dialog", { name: /Link your/ })).toBeNull();
    });

    it("reads the apps again until the new one is running", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      vi.mocked(api.fetchBridges)
        .mockResolvedValueOnce([bridgeDetail()])
        .mockResolvedValueOnce([{ ...added, status: "starting" }])
        .mockResolvedValue([added]);
      setup();
      render(<MessagingAppsPage />);

      await add("Report Slack added");
      expect(screen.queryByRole("dialog", { name: /Link your/ })).toBeNull();
      await act(async () => vi.advanceTimersByTimeAsync(2 * NEW_APP_READ_GAP_MS));

      expect(api.fetchBridges).toHaveBeenCalledTimes(3);
      expect(await screen.findByRole("dialog", { name: "Link your Slack account" })).toBeTruthy();
      vi.useRealTimers();
    });

    it("says linking didn't start when the app never shows as running", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      vi.mocked(api.fetchBridges).mockResolvedValue([{ ...added, status: "error" }]);
      setup();
      render(<MessagingAppsPage />);

      await add("Report Slack added");
      await act(async () => vi.advanceTimersByTimeAsync(NEW_APP_READS * NEW_APP_READ_GAP_MS));

      expect(api.fetchBridges).toHaveBeenCalledTimes(NEW_APP_READS);
      expect(screen.getByText(/New Slack isn't running yet, so linking your account there didn't start/)).toBeTruthy();
      expect(screen.queryByRole("dialog", { name: /Link your/ })).toBeNull();
      vi.useRealTimers();
    });

    it("says linking didn't start when the apps can't be read", async () => {
      vi.mocked(api.fetchBridges).mockRejectedValue(new Error("Bad gateway"));
      setup();
      render(<MessagingAppsPage />);

      await add("Report Slack added");

      expect(
        await screen.findByText(/Couldn't check that New Slack is running, so linking your account there didn't start \(Bad gateway\)/),
      ).toBeTruthy();
      expect(screen.queryByRole("dialog", { name: /Link your/ })).toBeNull();
    });

    it("leaves linking closed where you already have an account there", async () => {
      vi.mocked(api.fetchBridges).mockResolvedValue([bridgeDetail(), added]);
      vi.mocked(api.fetchMyIdentities).mockResolvedValue([linkedIdentity({ bridge_id: "b-new" })]);
      setup();
      render(<MessagingAppsPage />);

      await add("Report Slack added");
      await waitFor(() => expect(api.fetchBridges).toHaveBeenCalled());
      await act(async () => {});

      expect(screen.queryByRole("dialog", { name: /Link your/ })).toBeNull();
    });
  });
});
