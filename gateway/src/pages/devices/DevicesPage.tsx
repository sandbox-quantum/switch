import AddCircleOutline from "@mui/icons-material/AddCircleOutline";
import DeleteOutline from "@mui/icons-material/DeleteOutline";
import EditOutlined from "@mui/icons-material/EditOutlined";
import LinkOffOutlined from "@mui/icons-material/LinkOffOutlined";
import PauseCircleOutline from "@mui/icons-material/PauseCircleOutline";
import PlayCircleOutline from "@mui/icons-material/PlayCircleOutline";
import RestartAltOutlined from "@mui/icons-material/RestartAltOutlined";
import { Alert, Box, Button, CircularProgress, Stack, Tooltip, Typography } from "@mui/material";
import type { GridColDef } from "@mui/x-data-grid";
import {
  type DeviceFilter,
  DevicesGrid,
  DevicesHeader,
  shownFilter,
} from "@switch-console/chat-ui/components/devices-settings";
import type { MachineCategory } from "@switch-console/chat-ui/model/device-state";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { QueryClientProvider } from "@tanstack/react-query";
import { type ReactNode, useCallback, useMemo, useState } from "react";
import { Navigate, useSearchParams } from "react-router";
import ConfirmDialog from "../../components/ConfirmDialog";
import DataTable, { TableEmptyState } from "../../components/DataTable";
import InfoTip from "../../components/InfoTip";
import PageBanner from "../../components/PageBanner";
import PageHeader from "../../components/PageHeader";
import type { RowAction } from "../../components/RowActionsMenu";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import { useAuth } from "../../data/AuthContext";
import { deleteAgent } from "../../data/api";
import type { Capabilities } from "../../data/capabilities";
import { listScopeOf } from "../../data/listScope";
import {
  type Controller,
  type ManagedAgent,
  type Operation,
  createOperation,
  fetchControllers,
  fetchManagedAgents,
  unmanageAgent,
  updateManagedAgent,
} from "../../data/management";
import { absoluteTitle, formatRelative } from "../../theme/format";
import { providersQueryClient } from "../ai-providers/DeviceProviders";
import { NewAgentDialog } from "../agents/NewAgentDialog";
import AddMachineDialog from "../machines/AddMachineDialog";
import ManagedAgentDialog from "../machines/ManagedAgentDialog";
import ManagedAgentsTable, { type ManagedAgentTableRow, managedAgentRows } from "./ManagedAgentsTable";
import { type Notice, devicePath, unreachable, useDevicesData, useWebDevicesHost } from "./webDevices";

function errorMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/** What an operation's owner needs to know of it: the failure, or that it worked. */
function operationOutcome(operation: Operation): string {
  const error = operation.result?.error as { message?: string } | undefined;
  if (operation.state === "failed") return error?.message ?? "Failed";
  if (operation.state === "succeeded") return "Done";
  if (operation.state === "claimed") return "In progress";
  return operation.state.charAt(0).toUpperCase() + operation.state.slice(1);
}

/** The workspace's devices and the agents managed on them, or a member's
 *  own: everyone's to an admin, who removes any of them, and each person's
 *  own to edit and run. The devices are Switch Console's list, each opening
 *  its own page. */
export default function DevicesPage() {
  const { session, capabilities } = useAuth();
  const tenant = session?.tenant;
  if (!session || !tenant) return <CircularProgress />;

  const scope = listScopeOf(capabilities);
  return (
    <QueryClientProvider client={providersQueryClient}>
      <Devices
        // A change of role changes what the lists hold; start them again.
        key={scope}
        showOwner={scope === "workspace"}
        user={{ id: session.user.id, name: session.user.name }}
        workspace={tenant.name}
        capabilities={capabilities}
      />
    </QueryClientProvider>
  );
}

function Devices({
  showOwner,
  user,
  workspace,
  capabilities,
}: {
  showOwner: boolean;
  user: { id: string; name: string };
  workspace: string;
  capabilities: Capabilities;
}) {
  const [params] = useSearchParams();
  const data = useDevicesData(user);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const [filter, setFilter] = useState<DeviceFilter>("all");
  const categories: MachineCategory[] = capabilities.features.hosted_agents ? ["cloud", "computer"] : ["computer"];
  // The caller's own devices and agents, in full, read when a dialog that
  // edits an agent opens: the list carries only what the table shows.
  const [own, setOwn] = useState<{ controllers: Controller[]; agents: ManagedAgent[] } | null>(null);
  const [editingAgent, setEditingAgent] = useState<ManagedAgent | null>(null);
  const [newAgentOpen, setNewAgentOpen] = useState(false);
  // What each confirmation shows, kept after it closes so it fades out with
  // its words; the `…Open` flags alone open and close them.
  const [unmanaging, setUnmanaging] = useState<ManagedAgentTableRow | null>(null);
  const [unmanageOpen, setUnmanageOpen] = useState(false);
  const [deleting, setDeleting] = useState<ManagedAgentTableRow | null>(null);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const { refresh, label } = data;
  const { host, dialogs } = useWebDevicesHost({
    userId: user.id,
    devices: data.devices,
    label,
    capabilities,
    showOwner,
    setNotice,
    refresh,
    onRemoved: null,
  });

  const act = useCallback(
    async (done: string, action: () => Promise<unknown>) => {
      try {
        await action();
        setNotice({ severity: "success", text: done });
      } catch (err) {
        setNotice({ severity: "error", text: errorMessage(err) });
      }
      await refresh();
    },
    [refresh],
  );

  /** Read the caller's own devices and agents, for a dialog that edits one. */
  const loadOwn = useCallback(async () => {
    try {
      const [controllers, agents] = await Promise.all([fetchControllers(), fetchManagedAgents()]);
      const loaded = { controllers, agents };
      setOwn(loaded);
      return loaded;
    } catch (err) {
      setNotice({ severity: "error", text: `Couldn't load your devices: ${errorMessage(err)}` });
      return null;
    }
  }, []);

  const workspaceData = data.workspace.data;
  const agentRows = useMemo(() => managedAgentRows(workspaceData?.managed_agents ?? []), [workspaceData]);

  const agentActions = useCallback(
    (row: ManagedAgentTableRow): RowAction[] => {
      const actions: RowAction[] = [];
      const name = row.display_name ?? row.name;
      if (row.can_edit) {
        const notPlaced = row.controller_id === null ? "It isn't on a device. Edit it to put it on one." : null;
        const deviceName = row.controller_name ?? "Its device";
        const away = notPlaced ? null : unreachable(deviceName, row.controller_state ?? "unknown");
        const running = row.desired_state === "running";
        // What is wanted is kept, and the device acts on it when it is back:
        // pausing an agent on a device that is off keeps it from starting
        // again when it comes back. A restart is only for now.
        actions.push({
          label: running ? "Pause" : "Start",
          icon: running ? <PauseCircleOutline fontSize="small" /> : <PlayCircleOutline fontSize="small" />,
          disabledReason: notPlaced,
          onClick: () =>
            void act(
              `${running ? "Pausing" : "Starting"} ${name}.${away ? ` ${deviceName} does it once it's back.` : ""}`,
              () => updateManagedAgent(row.agent_id, { desired_state: running ? "stopped" : "running" }),
            ),
        });
        actions.push({
          label: "Restart",
          icon: <RestartAltOutlined fontSize="small" />,
          disabledReason: notPlaced ?? away ?? (running ? null : "It's paused. Start it instead."),
          onClick: () =>
            void act(`Asked to restart ${name}.`, () =>
              createOperation({
                controller_id: row.controller_id as string,
                agent_id: row.agent_id,
                kind: "agent.restart",
                params: {},
              }),
            ),
        });
        actions.push({
          label: "Edit",
          icon: <EditOutlined fontSize="small" />,
          onClick: async () => {
            const loaded = await loadOwn();
            const agent = loaded?.agents.find((a) => a.agent_id === row.agent_id);
            if (agent) setEditingAgent(agent);
            else if (loaded) setNotice({ severity: "error", text: `${name} is no longer one of your managed agents.` });
          },
        });
      }
      if (row.can_delete) {
        actions.push({
          label: "Stop managing",
          icon: <LinkOffOutlined fontSize="small" />,
          onClick: () => {
            setUnmanaging(row);
            setUnmanageOpen(true);
          },
        });
        actions.push({
          label: "Delete",
          icon: <DeleteOutline fontSize="small" />,
          destructive: true,
          onClick: () => {
            setDeleting(row);
            setDeleteOpen(true);
          },
        });
      }
      return actions;
    },
    [act, loadOwn],
  );

  const deviceNames = useMemo(
    () => new Map((data.devices ?? []).map((device) => [device.detail.id, device.detail.name])),
    [data.devices],
  );
  const agentNames = useMemo(() => new Map(agentRows.map((row) => [row.agent_id, row.display_name ?? row.name])), [agentRows]);
  const operationColumns = useMemo<GridColDef<Operation>[]>(
    () => [
      {
        field: "kind",
        headerName: "Operation",
        width: 160,
        valueGetter: (value) =>
          value === "agent.restart"
            ? "Restart"
            : value === "provider.recheck"
              ? "Re-check"
              : value === "controller.restart"
                ? "Restart device"
                : value,
      },
      {
        field: "target",
        headerName: "Target",
        flex: 1,
        minWidth: 160,
        valueGetter: (_value, row) =>
          (row.agent_id ? agentNames.get(row.agent_id) : null) ??
          `${deviceNames.get(row.controller_id) ?? "A removed device"}${row.params.provider ? ` · ${label(String(row.params.provider))}` : ""}`,
      },
      {
        field: "outcome",
        headerName: "Outcome",
        flex: 1.5,
        minWidth: 200,
        valueGetter: (_value, row) => operationOutcome(row),
      },
      {
        field: "created_at",
        headerName: "Asked",
        width: 130,
        renderCell: ({ row }) => (
          <Tooltip title={absoluteTitle(row.created_at)}>
            <span>{formatRelative(row.created_at)}</span>
          </Tooltip>
        ),
      },
    ],
    [agentNames, deviceNames, label],
  );
  const recentOperations = useMemo(
    () => [...(workspaceData?.operations ?? [])].sort((a, b) => b.created_at.localeCompare(a.created_at)).slice(0, 10),
    [workspaceData],
  );

  const deepLink = params.get("device");
  if (deepLink) return <Navigate to={devicePath(deepLink)} replace />;

  const emptyAgents = (
    <TableEmptyState title="No managed agents yet">Place one on a device to get started.</TableEmptyState>
  );
  const loadError = data.errors.workspace;

  let body: ReactNode;
  if (data.devices === undefined || data.agents === undefined) {
    body =
      loadError === null ? (
        <CircularProgress aria-label="Loading devices" />
      ) : (
        <Alert
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={() => void refresh()}>
              Retry
            </Button>
          }
        >
          Couldn't load the devices: {loadError}
        </Alert>
      );
  } else {
    body = (
      <Stack spacing={4}>
        <div className={SHARED_UI_CLASS}>
          <DevicesGrid
            machines={data.devices.map((device) => device.detail)}
            managed={{ data: data.agents, isError: false }}
            filter={shownFilter(filter, categories)}
            notices={null}
            emptyText={{
              none: showOwner
                ? `No devices in ${workspace} yet. Add one to start running agents.`
                : `You have no devices in ${workspace} yet. Add one to start running agents.`,
              category: (category) =>
                category === "cloud"
                  ? "Your Switch Cloud device shows here once you create an agent with Switch Cloud as its run location."
                  : "A computer joins once it is enrolled with Add device.",
            }}
            host={host}
          />
        </div>
        <Box>
          <PageHeader
            sx={{ mb: 2 }}
            title={
              <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                <Typography variant="subtitle1" component="h2" sx={{ fontWeight: 600 }}>
                  Managed agents
                </Typography>
                <InfoTip>"Wanted" is what its owner asked for; "Actual" is what its device last reported.</InfoTip>
              </Stack>
            }
            actions={
              <Button
                variant="outlined"
                startIcon={<AddCircleOutline />}
                onClick={() => setNewAgentOpen(true)}
              >
                New managed agent
              </Button>
            }
          />
          <ManagedAgentsTable
            rows={agentRows}
            showOwner={showOwner}
            providerLabel={label}
            actionsFor={agentActions}
            emptyState={emptyAgents}
          />
        </Box>
        <Box>
          <Typography variant="subtitle1" component="h2" sx={{ fontWeight: 600, mb: 2 }}>
            Recent operations
          </Typography>
          <DataTable
            rows={recentOperations}
            columns={operationColumns}
            height={108 + 52 * Math.max(1, recentOperations.length)}
            pageSize={10}
            emptyState={
              <TableEmptyState title="Nothing sent to a device yet">
                What Switch asks a device to do is listed here.
              </TableEmptyState>
            }
          />
        </Box>
      </Stack>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flexGrow: 1, minHeight: 0 }}>
      <div className={SHARED_UI_CLASS}>
        <DevicesHeader
          description={
            showOwner
              ? `Devices that host agents in ${workspace}, yours and everyone else's.`
              : `Devices that host your agents in ${workspace}.`
          }
          categories={categories}
          filter={filter}
          onFilterChange={setFilter}
          onAddDevice={() => setAddOpen(true)}
        />
      </div>

      <Stack spacing={2} sx={{ my: 2, "&:empty": { display: "none" } }}>
        {data.devices !== undefined && loadError !== null && (
          <PageBanner
            tone="warning"
            action={
              <Button color="inherit" size="small" onClick={() => void refresh()}>
                Retry
              </Button>
            }
          >
            Couldn't refresh the devices: {loadError}. This is the list as last loaded.
          </PageBanner>
        )}
        {data.errors.controllers !== null && (
          <PageBanner tone="warning">Couldn't read your own devices in full, so they show as the list has them: {data.errors.controllers}</PageBanner>
        )}
        {data.errors.cloud !== null && (
          <PageBanner tone="warning">Couldn't read your cloud device, so it may be missing: {data.errors.cloud}</PageBanner>
        )}
        {data.errors.providers !== null && <PageBanner tone="warning">{data.errors.providers}</PageBanner>}
        {notice && notice.severity !== "success" && (
          <Alert severity={notice.severity} onClose={() => setNotice(null)}>
            {notice.text}
          </Alert>
        )}
      </Stack>

      {body}

      <AddMachineDialog open={addOpen} onClose={() => setAddOpen(false)} />

      {dialogs}

      <ManagedAgentDialog
        open={editingAgent !== null}
        agent={editingAgent}
        controllers={own?.controllers ?? []}
        providers={data.providers ?? []}
        onClose={() => setEditingAgent(null)}
        onSaved={() => void refresh()}
      />

      <NewAgentDialog open={newAgentOpen} onClose={() => setNewAgentOpen(false)} onAddOutsideAgent={null} />

      <ConfirmDialog
        open={unmanageOpen}
        title="Stop managing agent"
        tone="destructive"
        confirmLabel="Stop managing"
        description={
          unmanaging &&
          `Stop managing ${unmanaging.display_name ?? unmanaging.name}? ${
            unmanaging.controller_name ? `It stops running on ${unmanaging.controller_name}. ` : ""
          }The agent itself stays, with its rooms, and can be managed again later.`
        }
        onClose={() => setUnmanageOpen(false)}
        onConfirm={async () => {
          if (!unmanaging) return;
          try {
            await unmanageAgent(unmanaging.agent_id);
          } finally {
            void refresh();
          }
          setNotice({ severity: "success", text: `Stopped managing ${unmanaging.display_name ?? unmanaging.name}.` });
        }}
      />

      <ConfirmDialog
        open={deleteOpen}
        title="Delete agent"
        tone="destructive"
        confirmLabel="Delete"
        description={
          deleting &&
          `Delete ${deleting.display_name ?? deleting.name}? ${
            deleting.controller_name ? `It stops running on ${deleting.controller_name}, and its` : "Its"
          } tools and models are removed. This can't be undone.`
        }
        onClose={() => setDeleteOpen(false)}
        onConfirm={async () => {
          if (!deleting) return;
          const name = deleting.display_name ?? deleting.name;
          let failures: string[];
          try {
            failures = (await deleteAgent(deleting.agent_id)).bridge_cleanup_failures;
          } finally {
            void refresh();
          }
          setNotice(
            failures.length > 0
              ? {
                  severity: "warning",
                  text: `Deleted ${name}, but its chat platform clean-up did not finish (${failures.join("; ")}). It finishes when that bridge next starts.`,
                }
              : { severity: "success", text: `Deleted ${name}.` },
          );
        }}
      />
      <SuccessSnackbar
        message={notice?.severity === "success" ? notice.text : null}
        onClose={() => setNotice(null)}
      />
    </Box>
  );
}
