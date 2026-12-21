import { Bot, Copy, ExternalLink, KeyRound, Link, Plus, RotateCw, ShieldCheck, Trash2, Unplug, Users } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Snackbar,
  Stack,
  Switch,
  Tooltip,
  Typography,
} from "@mui/material";
import type { ConnectedMessagingApp } from "@switch-console/chat-ui/components/connect-messaging-app";
import type { BridgeConfigField } from "@switch-console/chat-ui/contracts/switch-servers";
import { webPageChannelLinks } from "@switch-console/chat-ui/model/channel-links";
import { bridgeConfigFields } from "@switch-console/chat-ui/model/connect-messaging-app";
import { offersTokenReplacement, tokenFields } from "@switch-console/chat-ui/model/replace-token";
import { offersAgentBots } from "@switch-console/chat-ui/model/zulip-agent-bots";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import ConfirmDialog from "../../components/ConfirmDialog";
import InfoTip from "../../components/InfoTip";
import DataTable, { type TableColumn, TableEmptyState } from "../../components/DataTable";
import PageHeader from "../../components/PageHeader";
import RowActionsMenu, { type RowAction } from "../../components/RowActionsMenu";
import type {
  BridgeDetail,
  BridgeUpdateInput,
  InstalledApp,
  UnconfirmedLink,
} from "@switch-console/switch-client/contracts/messaging";
import { messagingClient } from "../../data/clients";
import { openChannelLink } from "../../data/channelLinks";
import { useAuth } from "../../data/AuthContext";
import { openInstallTab, whenBack } from "../../data/installTab";
import { useBridges, useBridgeTypes, useInstallablePlatforms, useInstalledApps } from "../../data/hooks";
import { formatDate, platformLabel, pluralize, sentenceCase, TABULAR_SX } from "../../theme/format";
import AddToChatDialog from "../collaborations/AddToChatDialog";
import AttentionBanner, { type AttentionAction } from "../collaborations/AttentionBanner";
import { useRereadWhileStarting } from "../collaborations/deviceLinkCalls";
import DeleteConnectionText from "../collaborations/DeleteConnectionText";
import { deleteConnection, installsBacking } from "../collaborations/deleteConnection";
import DisconnectAppDialog from "../collaborations/DisconnectAppDialog";
import RegisterMessagingAppDialog from "../collaborations/RegisterMessagingAppDialog";
import ReplaceTokenDialog from "../collaborations/ReplaceTokenDialog";
import TeamPlacementNotice from "../collaborations/TeamPlacementNotice";
import TeamsPlacementDialog from "../collaborations/TeamsPlacementDialog";
import ZulipAgentBotsDialog from "../collaborations/ZulipAgentBotsDialog";
import { useAppLogos } from "./appLogos";
import { accountHandle, statusColor } from "./chatAccounts";
import LinkAgainDialog from "./LinkAgainDialog";
import { useMyAccounts } from "./useMyAccounts";
import YourAccountsSection, { type LinkOffer } from "./YourAccountsSection";

type AppRow = BridgeDetail & { id: string };

/** Older links per app: how many, or why they could not be counted. */
type OlderLinks = Record<string, { links: UnconfirmedLink[] } | { error: string }>;

type Notice = { severity: "success" | "error"; text: string };

/** How often the page re-reads your accounts while one waits to be confirmed
 * from the account, slower than the dialog's own watch. */
const WAITING_POLL_MS = 10_000;

/** How many times, and how far apart, the page reads the apps for one just
 * added to show as running before it offers to link an account there. */
export const NEW_APP_READS = 5;
export const NEW_APP_READ_GAP_MS = 2000;

const PINNED = ["actions"];
const NO_INSTALLS: InstalledApp[] = [];
const BUSIEST_FIRST = { field: "room_count", sort: "desc" } as const;

const SEARCH = {
  label: "Search apps",
  text: (row: AppRow) => `${row.display_name} ${platformLabel(row.bridge_type)}`,
};

/** What a row's controls need that changes as the admin works: which app is
 * saving, how to save, what its menu offers. Read from context by the cells,
 * so the table's columns never depend on it: a new column model drops any
 * width the admin dragged. */
interface RowControls {
  savingId: string | null;
  save: (app: BridgeDetail, update: BridgeUpdateInput) => Promise<void>;
  actionsOf: (row: AppRow) => RowAction[];
}

const RowControlsContext = createContext<RowControls | null>(null);

function useRowControls(): RowControls {
  const controls = useContext(RowControlsContext);
  if (controls === null) throw new Error("a messaging app row rendered outside its table");
  return controls;
}

/**
 * Workspace settings › Messaging apps.
 *
 * Two sections with two owners. The table is the workspace's messaging apps
 * and their settings, so it is for whoever administers the workspace; a
 * member sees no read-only copy of it. "Your accounts" is each person's own
 * side of those apps, and everyone has it. A member also keeps the chats of a
 * platform that joins Switch one chat at a time (Telegram), since Switch lets
 * them add and disconnect those.
 */
export default function MessagingAppsPage() {
  const { capabilities, session, user } = useAuth();
  const isAdmin = capabilities.administersWorkspace;
  const workspaceName = session?.tenant?.name ?? "this workspace";
  // Whether this workspace is one of the viewer's own: the platform operator
  // may be in one they entered without belonging to it.
  const standsHere = session?.tenants.some((t) => t.id === session.tenant?.id) ?? false;
  const { data: bridges, loading, error: loadError, refetch } = useBridges();
  const { data: installs, refetch: refetchInstalls } = useInstalledApps();
  // Read again now and then while a link waits to be confirmed: the number
  // is often tapped on a phone after the dialog is closed, and the row should
  // not go on saying it waits.
  const [awaiting, setAwaiting] = useState(false);
  const accounts = useMyAccounts(awaiting ? WAITING_POLL_MS : null);
  useEffect(() => {
    setAwaiting(
      (accounts.pending ?? []).length > 0 || (accounts.linked ?? []).some((i) => i.awaiting_confirmation),
    );
  }, [accounts.pending, accounts.linked]);
  const logos = useAppLogos();
  const [registerOpen, setRegisterOpen] = useState(false);
  const [linkOffer, setLinkOffer] = useState<LinkOffer | null>(null);
  const [linkProblem, setLinkProblem] = useState<string | null>(null);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const appsFailed = loadError !== null && bridges === null;
  // Both stable, so the table's columns, which depend on this, are not
  // rebuilt on every render (a rebuilt column model drops a dragged width).
  const refreshAccounts = accounts.refresh;
  const refreshAll = useCallback(() => {
    refetch();
    refreshAccounts();
    refetchInstalls();
  }, [refetch, refreshAccounts, refetchInstalls]);
  const rereadWhileStarting = useRereadWhileStarting(refreshAll);

  // Adding an app goes straight on to linking your own account there, as in
  // Console: an admin back from installing it would not know that is still
  // to do. Not where the app has no directory to search, since nobody has
  // written to a connection made a moment ago and there is nobody to find.
  const connected = useCallback(
    async (added: ConnectedMessagingApp) => {
      const askedAt = Date.now();
      refreshAll();
      setLinkProblem(null);
      if (!added.directorySearchSupported) return;
      let app: BridgeDetail | undefined;
      let reads = 0;
      try {
        while (reads < NEW_APP_READS && app?.status !== "active") {
          if (reads > 0) await new Promise((resolve) => setTimeout(resolve, NEW_APP_READ_GAP_MS));
          if (!alive.current) return;
          app = ((await messagingClient.bridges()) ?? []).find((b) => b.bridge_id === added.bridgeId);
          reads += 1;
        }
      } catch (e) {
        if (alive.current) {
          setLinkProblem(
            `Couldn't check that ${added.displayName} is running, so linking your account there didn't start (${e instanceof Error ? e.message : String(e)}). Link it below.`,
          );
        }
        return;
      }
      if (!alive.current) return;
      if (app?.status !== "active") {
        setLinkProblem(
          `${added.displayName} isn't running yet, so linking your account there didn't start. Link it below once it is.`,
        );
        return;
      }
      // The list read when the app was added showed it not running yet.
      if (reads > 1) refetch();
      setLinkOffer({ app, askedAt });
    },
    [refreshAll, refetch],
  );
  const offerSettled = useCallback(() => setLinkOffer(null), []);

  return (
    <Box>
      <PageHeader
        sx={{ mb: 3 }}
        title={<Typography variant="h5">Messaging apps</Typography>}
        description={
          <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
            {`The messaging apps available to people in ${workspaceName}. Admins control which messaging apps are enabled and members link their own accounts.`}
          </Typography>
        }
        actions={
          isAdmin && (
            <Button variant="contained" startIcon={<Plus size="1em" />} onClick={() => setRegisterOpen(true)}>
              Add messaging app
            </Button>
          )
        }
      />

      {isAdmin && (
        <ConnectedApps
          workspaceName={workspaceName}
          bridges={bridges}
          installs={installs ?? NO_INSTALLS}
          installsKnown={installs !== null}
          loading={loading && bridges === null}
          failed={appsFailed}
          staleError={bridges !== null ? loadError : null}
          logos={logos}
          onChanged={refreshAll}
        />
      )}

      <Box sx={{ mt: isAdmin ? 5 : 0 }}>
        {linkProblem !== null && (
          <Alert severity="warning" sx={{ mb: 2 }} onClose={() => setLinkProblem(null)}>
            {linkProblem}
          </Alert>
        )}
        <YourAccountsSection
          apps={bridges}
          appsFailed={appsFailed}
          accounts={accounts}
          logos={logos}
          currentUserId={user?.id ?? null}
          standsHere={standsHere}
          showHeading={isAdmin}
          linkOffer={linkOffer}
          onLinkOfferSettled={offerSettled}
        />
      </Box>

      {/* Read again however the dialog closes: a linked phone makes its
          connection at the scan, and the dialog may be closed before Done,
          even before the connection exists. */}
      <RegisterMessagingAppDialog
        open={registerOpen}
        initialType=""
        onClose={() => {
          setRegisterOpen(false);
          refreshAll();
        }}
        onSuccess={(app) => void connected(app)}
        onLeftStarting={rereadWhileStarting}
      />
    </Box>
  );
}

/** The admin's table of the workspace's messaging apps, with everything that
 * changes one. */
function ConnectedApps({
  workspaceName,
  bridges,
  installs,
  installsKnown,
  loading,
  failed,
  staleError,
  logos,
  onChanged,
}: {
  workspaceName: string;
  bridges: BridgeDetail[] | null;
  /** The live and ended installs of this deployment's own apps, which decide
   * whether an app is disconnected or deleted. */
  installs: InstalledApp[];
  /** Whether `installs` was read, rather than standing in for installs not known. */
  installsKnown: boolean;
  loading: boolean;
  failed: boolean;
  /** A re-read that failed after the list loaded, which still shows. */
  staleError: string | null;
  logos: ReadonlyMap<string, string>;
  onChanged: () => void;
}) {
  const { data: installablePlatforms } = useInstallablePlatforms();
  const { data: bridgeTypes } = useBridgeTypes();
  const [savingId, setSavingId] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [approvingId, setApprovingId] = useState<string | null>(null);
  const [restartingId, setRestartingId] = useState<string | null>(null);
  const [installTarget, setInstallTarget] = useState<BridgeDetail | null>(null);
  const [teamsTarget, setTeamsTarget] = useState<BridgeDetail | null>(null);
  const [linkAgainTarget, setLinkAgainTarget] = useState<BridgeDetail | null>(null);
  const [relinkTarget, setRelinkTarget] = useState<BridgeDetail | null>(null);
  const [agentBotsTarget, setAgentBotsTarget] = useState<BridgeDetail | null>(null);
  const [replaceTarget, setReplaceTarget] = useState<{
    bridge: BridgeDetail;
    fields: BridgeConfigField[];
  } | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<BridgeDetail | null>(null);
  const [disconnectTarget, setDisconnectTarget] = useState<InstalledApp | null>(null);
  const [olderTarget, setOlderTarget] = useState<{ app: BridgeDetail; links: UnconfirmedLink[] } | null>(null);
  const [olderLinks, setOlderLinks] = useState<OlderLinks>({});
  const rereadWhileStarting = useRereadWhileStarting(onChanged);

  // Busiest first, as the table opens with its arrow on Rooms; by name among
  // apps with as many rooms, an order the table's sort keeps.
  const rows = useMemo<AppRow[]>(
    () =>
      [...(bridges ?? [])]
        .sort((a, b) => b.room_count - a.room_count || a.display_name.localeCompare(b.display_name))
        .map((b) => ({ ...b, id: b.bridge_id })),
    [bridges],
  );

  // The links each app still trusts from before links had to be confirmed,
  // for the menu item that stops trusting them. Keyed on the ids, so a
  // re-read of the same apps does not ask again.
  const managedKey = rows
    .filter((row) => row.can_manage)
    .map((row) => row.bridge_id)
    .join(",");
  useEffect(() => {
    if (managedKey === "") return;
    let current = true;
    void Promise.all(
      managedKey.split(",").map(async (id) => {
        try {
          return [id, { links: await messagingClient.unconfirmedLinks(id) }] as const;
        } catch (e) {
          return [id, { error: e instanceof Error ? e.message : String(e) }] as const;
        }
      }),
    ).then((found) => {
      if (current) setOlderLinks(Object.fromEntries(found));
    });
    return () => {
      current = false;
    };
  }, [managedKey]);

  const save = useCallback(
    async (app: BridgeDetail, update: BridgeUpdateInput) => {
      setSavingId(app.bridge_id);
      try {
        await messagingClient.updateBridge(app.bridge_id, update);
      } catch (e) {
        setNotice({ severity: "error", text: e instanceof Error ? e.message : "Failed to save the change" });
      } finally {
        setSavingId(null);
        onChanged();
      }
    },
    [onChanged],
  );

  // Re-approval is the same install flow "Add to…" starts: the same
  // workspace approving again refreshes the existing install.
  const approveAgain = async (app: BridgeDetail) => {
    const tab = openInstallTab();
    setApprovingId(app.bridge_id);
    try {
      tab.open(await messagingClient.beginAppInstall(app.bridge_type));
      whenBack(onChanged);
    } catch (e) {
      tab.cancel();
      setNotice({ severity: "error", text: e instanceof Error ? e.message : "Failed to start the install" });
    } finally {
      setApprovingId(null);
    }
  };

  // Approving again re-runs the distributed Teams app's install, which no app
  // the workspace registered itself has. Linking again opens the phone link,
  // exactly where the server says a new link resolves the attention: never
  // for the phone's confirmation or a captcha.
  const attentionAction = (row: AppRow): AttentionAction | null => {
    if (!row.can_manage) return null;
    if (row.team_placement_supported && (installablePlatforms ?? []).includes(row.bridge_type)) {
      return {
        label: "Approve again",
        busy: approvingId === row.bridge_id,
        onClick: () => void approveAgain(row),
      };
    }
    if (row.attention_action === "link_again") {
      return { label: "Link again", busy: false, onClick: () => setLinkAgainTarget(row) };
    }
    // On the workspace's own daemon, into this connection: connecting afresh
    // would make a second one to the same daemon.
    if (row.attention_action === "link_again_own_daemon") {
      return { label: "Link again", busy: false, onClick: () => setRelinkTarget(row) };
    }
    return null;
  };

  const restart = async (app: BridgeDetail) => {
    setRestartingId(app.bridge_id);
    try {
      await messagingClient.restartBridge(app.bridge_id);
      setNotice({ severity: "success", text: `Restarted ${app.display_name}.` });
    } catch (e) {
      setNotice({
        severity: "error",
        text: `Could not restart ${app.display_name}: ${e instanceof Error ? e.message : String(e)}`,
      });
    } finally {
      setRestartingId(null);
      onChanged();
    }
  };

  // Read again on opening, as the admin is about to agree to exactly the
  // list shown: links confirmed since the page loaded drop out of it.
  const reviewOlderLinks = async (app: BridgeDetail) => {
    try {
      const links = await messagingClient.unconfirmedLinks(app.bridge_id);
      setOlderLinks((current) => ({ ...current, [app.bridge_id]: { links } }));
      if (links.length > 0) setOlderTarget({ app, links });
      else setNotice({ severity: "success", text: `No older links are left in ${app.display_name}.` });
    } catch (e) {
      setNotice({
        severity: "error",
        text: `Could not read the older links in ${app.display_name}: ${e instanceof Error ? e.message : String(e)}`,
      });
    }
  };

  const copyWebhook = async (app: BridgeDetail, url: string) => {
    try {
      await navigator.clipboard.writeText(url);
      setNotice({ severity: "success", text: `Copied the webhook address for ${app.display_name}.` });
    } catch {
      setNotice({ severity: "error", text: `Could not copy. The address is ${url}` });
    }
  };

  const actionsOf = useCallback(
    (row: AppRow): RowAction[] => {
      const platform = platformLabel(row.bridge_type);
      const actions: RowAction[] = [];
      if (row.can_manage && row.team_placement_supported) {
        actions.push({
          label: "Manage Microsoft Teams…",
          icon: <Users size={18} />,
          onClick: () => setTeamsTarget(row),
        });
      }
      if (row.can_manage && (row.install_links ?? []).length > 0) {
        actions.push({
          label: "Add to a chat…",
          icon: <Link size={18} />,
          onClick: () => setInstallTarget(row),
        });
      }
      if (row.home_url) {
        const url = row.home_url;
        actions.push({
          label: `Open in ${platform}`,
          icon: <ExternalLink size={18} />,
          onClick: () => openChannelLink(url),
        });
        const inBrowser = webPageChannelLinks(url).browser;
        if (inBrowser) {
          actions.push({
            label: `Open ${platform} in browser`,
            icon: <ExternalLink size={18} />,
            onClick: () => window.open(inBrowser, "_blank", "noopener,noreferrer"),
          });
        }
      }
      if (row.can_manage && row.receives_webhooks) {
        const url = row.webhook_url;
        actions.push({
          label: "Copy webhook address",
          icon: <Copy size={18} />,
          onClick: () => url && void copyWebhook(row, url),
          disabledReason:
            url === null
              ? `${platform} sends events to a public address, and Switch's configuration has none. Set MESSAGING_PUBLIC_URL.`
              : null,
        });
      }
      const older = olderLinks[row.bridge_id];
      if (row.can_manage && older !== undefined) {
        if ("error" in older) {
          actions.push({
            label: "Require confirmation for older links…",
            icon: <ShieldCheck size={18} />,
            onClick: () => {},
            disabledReason: `Could not check for older links: ${older.error}`,
          });
        } else if (older.links.length > 0) {
          actions.push({
            label: `Require confirmation for older links (${older.links.length})…`,
            icon: <ShieldCheck size={18} />,
            onClick: () => void reviewOlderLinks(row),
          });
        }
      }
      const tokens = tokenFields(
        row.bridge_type,
        bridgeConfigFields(bridgeTypes?.find((type) => type.key === row.bridge_type)?.config_schema ?? {}),
      );
      const installState = !installsKnown
        ? undefined
        : installs.some((i) => i.bridge_id === row.bridge_id && i.status === "active")
          ? "installed"
          : "not-installed";
      if (
        row.can_manage &&
        offersTokenReplacement(
          { teamPlacementSupported: row.team_placement_supported, channelIdsRefused: row.channel_ids_refused ?? null },
          tokens,
          installState,
        )
      ) {
        actions.push({
          label: tokens.length === 1 ? "Replace token…" : "Replace tokens…",
          icon: <KeyRound size={18} />,
          onClick: () => setReplaceTarget({ bridge: row, fields: tokens }),
        });
      }
      if (row.can_manage && offersAgentBots(row.bridge_type)) {
        actions.push({
          label: "Agent bots…",
          icon: <Bot size={18} />,
          onClick: () => setAgentBotsTarget(row),
        });
      }
      if (row.can_manage) {
        actions.push({
          label: restartingId === row.bridge_id ? "Restarting…" : "Restart",
          icon: <RotateCw size={18} />,
          onClick: () => void restart(row),
          disabledReason: restartingId === row.bridge_id ? "Already restarting." : null,
        });
      }
      const backing = installsBacking(row, installs);
      if (backing.length > 0) {
        for (const install of backing) {
          if (!install.can_disconnect) continue;
          actions.push({
            label:
              backing.length === 1 ? "Disconnect…" : `Disconnect ${install.name ?? install.external_workspace_id}…`,
            icon: <Unplug size={18} />,
            destructive: true,
            onClick: () => setDisconnectTarget(install),
          });
        }
      } else if (row.can_delete) {
        actions.push({
          label: "Delete…",
          icon: <Trash2 size={18} />,
          destructive: true,
          onClick: () => setDeleteTarget(row),
        });
      }
      return actions;
    },
    [olderLinks, installs, installsKnown, bridgeTypes, restartingId],
  );

  const columns = useMemo<TableColumn<AppRow>[]>(
    () => [
      {
        field: "display_name",
        headerName: "Name",
        flex: 1,
        minWidth: 180,
        renderCell: ({ row }) => (
          <Stack direction="row" spacing={1} sx={{ alignItems: "center", height: "100%", minWidth: 0 }}>
            <Typography variant="body2" noWrap sx={{ fontWeight: 500 }}>
              {row.display_name}
            </Typography>
            {row.is_default && (
              <Tooltip title="New rooms use this app when none is chosen.">
                <Chip size="small" label="Default" />
              </Tooltip>
            )}
          </Stack>
        ),
      },
      {
        field: "bridge_type",
        headerName: "Type",
        width: 170,
        valueGetter: (value) => platformLabel(String(value)),
        filter: { value: (row) => platformLabel(row.bridge_type) },
        renderCell: ({ row }) => {
          const logo = logos.get(row.bridge_type);
          return (
            <Chip
              size="small"
              variant="outlined"
              label={platformLabel(row.bridge_type)}
              icon={
                logo ? <Box component="img" src={logo} alt="" sx={{ width: 14, height: 14 }} /> : undefined
              }
            />
          );
        },
      },
      {
        field: "status",
        headerName: "Status",
        width: 120,
        filter: { value: (row) => sentenceCase(row.status) },
        renderCell: ({ row }) => (
          <Chip size="small" label={sentenceCase(row.status)} color={statusColor(row.status)} />
        ),
      },
      {
        field: "room_count",
        headerName: "Rooms",
        width: 90,
        type: "number",
        renderCell: ({ value }) => <Box sx={TABULAR_SX}>{String(value)}</Box>,
      },
      {
        field: "agent_greetings_enabled",
        headerName: "Agent greetings",
        width: 150,
        sortable: false,
        renderCell: ({ row, tabIndex }) => <GreetingsSwitch row={row} tabIndex={tabIndex} />,
      },
      {
        field: "channel_creation_enabled",
        headerName: "Channel creation",
        width: 160,
        sortable: false,
        renderCell: ({ row, tabIndex }) => <ChannelCreationSwitch row={row} tabIndex={tabIndex} />,
      },
      {
        field: "created_at",
        headerName: "Created",
        width: 130,
        valueFormatter: (value) => formatDate(value as string),
      },
      {
        field: "actions",
        headerName: "",
        width: 56,
        sortable: false,
        renderCell: ({ row, tabIndex }) => <RowMenu row={row} tabIndex={tabIndex} />,
      },
    ],
    [logos],
  );
  const controls = useMemo<RowControls>(() => ({ savingId, save, actionsOf }), [savingId, save, actionsOf]);

  const needsAttention = rows.filter((row) => row.attention);
  // Teams connections Switch is in no team on, while channel creation is on:
  // not shown to an admin who turned it off on purpose.
  const needsTeam = rows.flatMap((row) =>
    row.team_placement_supported && row.channel_creation_enabled && row.channel_creation_blocker
      ? [{ row, reason: row.channel_creation_blocker }]
      : [],
  );

  return (
    <Box component="section" aria-label={`Connected to ${workspaceName}`}>
      <Typography variant="h6" component="h2" sx={{ mb: 2 }}>
        Connected to {workspaceName}
      </Typography>

      {needsAttention.map((row) => (
        <AttentionBanner
          key={row.bridge_id}
          displayName={row.display_name}
          message={row.attention ?? ""}
          action={attentionAction(row)}
        />
      ))}

      {needsTeam.map(({ row, reason }) => (
        <TeamPlacementNotice
          key={row.bridge_id}
          displayName={row.display_name}
          reason={reason}
          onManage={row.can_manage ? () => setTeamsTarget(row) : null}
        />
      ))}

      {staleError !== null && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          Couldn&apos;t refresh the messaging apps, so this may be out of date. Reload the page to try again.
        </Alert>
      )}

      {loading ? (
        <CircularProgress aria-label="Loading the messaging apps" />
      ) : failed ? (
        <Alert severity="error">Could not load the messaging apps. Reload the page to try again.</Alert>
      ) : (
        <RowControlsContext.Provider value={controls}>
          <DataTable
            rows={rows}
            columns={columns}
            height={480}
            search={SEARCH}
            initialSort={BUSIEST_FIRST}
            pinnedRight={PINNED}
            emptyState={
              <TableEmptyState title="No messaging apps yet">
                Add one to bring your team's chat app into rooms.
              </TableEmptyState>
            }
          />
        </RowControlsContext.Provider>
      )}

      <AddToChatDialog bridge={installTarget} onClose={() => setInstallTarget(null)} />
      <TeamsPlacementDialog bridge={teamsTarget} onClose={() => setTeamsTarget(null)} onChanged={onChanged} />
      <ReplaceTokenDialog
        target={replaceTarget}
        onClose={() => setReplaceTarget(null)}
        onReplaced={(text) => {
          setNotice({ severity: "success", text });
          onChanged();
        }}
      />
      <ZulipAgentBotsDialog
        bridge={agentBotsTarget}
        onClose={() => setAgentBotsTarget(null)}
        onSaved={(text) => {
          setNotice({ severity: "success", text });
          onChanged();
        }}
      />

      {/* Like adding an app, linking again is read back however its dialog closes. */}
      <RegisterMessagingAppDialog
        open={linkAgainTarget !== null}
        initialType={linkAgainTarget?.bridge_type ?? ""}
        onClose={() => {
          setLinkAgainTarget(null);
          onChanged();
        }}
        onSuccess={onChanged}
        onLeftStarting={rereadWhileStarting}
      />

      <LinkAgainDialog
        app={relinkTarget}
        onClose={() => {
          setRelinkTarget(null);
          onChanged();
        }}
        onLinked={onChanged}
        onLeftStarting={rereadWhileStarting}
      />

      <ConfirmDialog
        open={deleteTarget !== null}
        title="Delete messaging app"
        description={deleteTarget && <DeleteConnectionText bridge={deleteTarget} />}
        confirmLabel="Delete"
        tone="destructive"
        onConfirm={async () => {
          if (deleteTarget === null) return;
          try {
            // A connection an install created is refused here, and the
            // refusal says to disconnect the app instead.
            await deleteConnection(deleteTarget);
          } finally {
            onChanged();
          }
        }}
        onClose={() => setDeleteTarget(null)}
      />

      <DisconnectAppDialog
        install={disconnectTarget}
        onClose={() => setDisconnectTarget(null)}
        onDisconnected={() => {
          setDisconnectTarget(null);
          onChanged();
        }}
      />

      <ConfirmDialog
        open={olderTarget !== null}
        title="Require confirmation for older links?"
        description={olderTarget && <OlderLinksText app={olderTarget.app} links={olderTarget.links} />}
        confirmLabel="Require confirmation"
        tone="plain"
        onConfirm={async () => {
          if (olderTarget === null) return;
          // Exactly the links listed here, not whichever are unconfirmed by now.
          const moved = await messagingClient.requireLinkConfirmation(olderTarget.app.bridge_id, olderTarget.links);
          setNotice({
            severity: "success",
            text:
              moved === 0
                ? "No links needed confirming."
                : `${pluralize(moved, "link")} now ${moved === 1 ? "needs" : "need"} confirming.`,
          });
          setOlderLinks((current) => ({ ...current, [olderTarget.app.bridge_id]: { links: [] } }));
          onChanged();
        }}
        onClose={() => setOlderTarget(null)}
      />

      <Snackbar
        open={notice !== null}
        autoHideDuration={notice?.severity === "error" ? null : 4000}
        onClose={() => setNotice(null)}
      >
        {notice ? (
          <Alert severity={notice.severity} onClose={() => setNotice(null)} sx={{ overflowWrap: "anywhere" }}>
            {notice.text}
          </Alert>
        ) : undefined}
      </Snackbar>
    </Box>
  );
}

function GreetingsSwitch({ row, tabIndex }: { row: AppRow; tabIndex: number }) {
  const { savingId, save } = useRowControls();
  return (
    <Switch
      size="small"
      checked={row.agent_greetings_enabled}
      disabled={!row.can_manage || savingId === row.bridge_id}
      slotProps={{ input: { "aria-label": `Agent greetings for ${row.display_name}`, tabIndex } }}
      onChange={(e) => void save(row, { agent_greetings_enabled: e.target.checked })}
    />
  );
}

function ChannelCreationSwitch({ row, tabIndex }: { row: AppRow; tabIndex: number }) {
  const { savingId, save } = useRowControls();
  return (
    <Stack direction="row" spacing={0.5} sx={{ alignItems: "center", height: "100%" }}>
      <Switch
        size="small"
        checked={row.channel_creation_supported && row.channel_creation_enabled}
        disabled={!row.can_manage || savingId === row.bridge_id || !row.channel_creation_supported}
        slotProps={{ input: { "aria-label": `Channel creation for ${row.display_name}`, tabIndex } }}
        onChange={(e) => void save(row, { channel_creation_enabled: e.target.checked })}
      />
      {/* "Off" and "this platform has no such thing" look alike as a greyed
          switch, so the second says so, where a keyboard can reach it. */}
      {!row.channel_creation_supported && (
        <InfoTip label={`Why channel creation is off for ${row.display_name}`}>
          {platformLabel(row.bridge_type)} can&apos;t create channels from Switch. Make the chat in the app and add
          the bot to it.
        </InfoTip>
      )}
    </Stack>
  );
}

function RowMenu({ row, tabIndex }: { row: AppRow; tabIndex: number }) {
  const { actionsOf } = useRowControls();
  return <RowActionsMenu label={`Actions for ${row.display_name}`} actions={actionsOf(row)} tabIndex={tabIndex} />;
}

/** Who stops being recognised, and until when, before an admin agrees to it. */
function OlderLinksText({ app, links }: { app: BridgeDetail; links: UnconfirmedLink[] }) {
  return (
    <>
      These links in {app.display_name} were made before links had to be confirmed, so nobody proved they own the
      account:
      <Box component="ul" sx={{ pl: 2.5, my: 1 }}>
        {links.map((link) => (
          <li key={`${link.id}:${link.user_id}`}>
            {link.user_name} as {accountHandle(link.external_username)}
          </li>
        ))}
      </Box>
      Each link stops counting now. Until its owner posts a code from that account, which they get under Your
      accounts on this page or in Switch Console, agents that answer only their owner won&apos;t recognise them in{" "}
      {app.display_name}.
    </>
  );
}
