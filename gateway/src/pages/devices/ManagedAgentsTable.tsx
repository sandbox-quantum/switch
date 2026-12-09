import { Chip, Stack, Tooltip, Typography } from "@mui/material";
import {
  type MachineRest,
  agentRestState,
  machineRestSentence,
} from "@switch-console/chat-ui/model/cloud-machine-state";
import { type ReactNode, useMemo } from "react";
import DataTable, { type FilterOption, type SelectFilter, type TableColumn } from "../../components/DataTable";
import RowActionsMenu, { type RowAction } from "../../components/RowActionsMenu";
import type { WorkspaceManagedAgent } from "../../data/management";
import { EM_DASH } from "../../theme/format";
import { type RestOf, agentDeviceRest } from "./cloudRests";

/** A managed agent as the table shows it; `workspace_name` is for a table
 *  across several workspaces. */
export interface ManagedAgentTableRow extends WorkspaceManagedAgent {
  id: string;
  workspace_name?: string;
}

/** Each managed agent as a table row, keyed by its agent. */
export function managedAgentRows(agents: readonly WorkspaceManagedAgent[]): ManagedAgentTableRow[] {
  return agents.map((agent) => ({ ...agent, id: agent.agent_id }));
}

const PROCESS_COLOR: Record<string, "success" | "warning" | "error" | "default"> = {
  running: "success",
  starting: "warning",
  pending: "warning",
  restarting: "warning",
  stopping: "default",
  stopped: "default",
  crashed: "error",
  failed: "error",
};

/** What its device last reported of the agent, or why there is nothing to
 *  report. Null for one placed nowhere. `rest` is why its device rests
 *  (`deviceRest`): a sleeping Switch Cloud device is said so, not offline. */
export function actualState(
  row: WorkspaceManagedAgent,
  rest: MachineRest | null,
): { label: string; color: "success" | "warning" | "error" | "default"; detail: string } | null {
  if (row.controller_id === null) return null;
  if (row.controller_state === "revoked")
    return {
      label: "device removed",
      color: "default",
      detail: "Its device was removed, so nothing runs this agent. Put it on another device to run it again.",
    };
  if (row.controller_state !== "online" && rest !== null) {
    const state = agentRestState(rest, "device");
    return {
      label: state.label.toLowerCase(),
      color: state.tone === "warning" ? "warning" : "default",
      detail: machineRestSentence("Its device", rest),
    };
  }
  if (row.controller_state === "offline")
    return {
      label: "device offline",
      color: "warning",
      detail: "Its device isn't connected to Switch, so this agent isn't reachable. It runs again once the device is back.",
    };
  if (row.controller_state === "unknown")
    return {
      label: "unknown",
      color: "default",
      detail: "Its device has never connected to Switch, so this agent's state isn't known.",
    };
  if (row.process === null)
    return { label: "not reported yet", color: "default", detail: "Its device hasn't reported this agent yet." };
  const why = [row.process_reason, row.process_detail].filter(Boolean).join(": ");
  return {
    label: row.process_reason ? `${row.process}: ${row.process_reason}` : row.process,
    color: PROCESS_COLOR[row.process] ?? "default",
    detail: why || "What its device last reported.",
  };
}

/** Whether its device is still to apply the latest change to the agent:
 *  only said of one whose device is connected and reporting it. */
export function stillUpdating(row: WorkspaceManagedAgent): boolean {
  return row.updating && row.controller_state === "online" && row.process !== null;
}

const byLabel = (a: FilterOption, b: FilterOption) => a.label.localeCompare(b.label);
const NOT_PLACED = "\u0000not-placed";

/** Kept stable: a fresh array each render would rebuild the grid's columns. */
const PINNED = ["actions"];
const TABLE_CHROME = 108;
const ROW = 56;
const PAGE_SIZE = 25;

/**
 * Managed agents, each with its owner when `showOwner`, and its workspace
 * when `showWorkspace`. "Wanted" is what its owner asked for, "Actual" what
 * its device last reported, drawn differently so a row where they disagree
 * stands out. `restOf` says why a device rests (`deviceRest`), where that is
 * known.
 */
export default function ManagedAgentsTable({
  rows,
  restOf,
  showOwner,
  showWorkspace = false,
  providerLabel,
  actionsFor,
  emptyState,
}: {
  rows: ManagedAgentTableRow[];
  restOf: RestOf;
  showOwner: boolean;
  showWorkspace?: boolean;
  providerLabel: (provider: string) => string;
  actionsFor: (row: ManagedAgentTableRow) => RowAction[];
  emptyState: ReactNode;
}) {
  const columns = useMemo<TableColumn<ManagedAgentTableRow>[]>(() => {
    const owners: FilterOption[] = [...new Map(rows.map((row) => [row.owner_id, row.owner_name])).entries()]
      .map(([value, label]) => ({ value, label }))
      .sort(byLabel);
    const workspaces: FilterOption[] = [...new Set(rows.flatMap((row) => (row.workspace_name ? [row.workspace_name] : [])))]
      .map((name) => ({ value: name, label: name }))
      .sort(byLabel);
    const devices: FilterOption[] = [
      ...[...new Map(rows.flatMap((row) => (row.controller_id ? [[row.controller_id, row.controller_name ?? row.controller_id]] : []))).entries()]
        .map(([value, label]) => ({ value, label }))
        .sort(byLabel),
      ...(rows.some((row) => row.controller_id === null) ? [{ value: NOT_PLACED, label: "Not placed" }] : []),
    ];
    const providers: FilterOption[] = [...new Set(rows.map((row) => row.provider))]
      .map((provider) => ({ value: provider, label: providerLabel(provider) }))
      .sort(byLabel);

    return [
      {
        field: "name",
        headerName: "Agent",
        flex: 1,
        minWidth: 180,
        // Its owner is under its name, so the column filters by owner.
        ...(showOwner && { filter: { value: (row: ManagedAgentTableRow) => row.owner_id, options: owners } }),
        renderCell: ({ row }) => (
          <Stack sx={{ justifyContent: "center", height: "100%", lineHeight: 1.3, overflow: "hidden" }}>
            <Typography variant="body2" noWrap sx={{ fontWeight: 500 }}>
              {row.display_name ?? row.name}
            </Typography>
            {showOwner && (
              <Typography variant="caption" noWrap sx={{
                color: "text.secondary"
              }}>
                {row.owner_name}
              </Typography>
            )}
          </Stack>
        ),
      },
      {
        field: "provider",
        headerName: "Provider",
        width: 150,
        filter: { value: (row) => row.provider, options: providers },
        valueGetter: (_value, row) => providerLabel(row.provider),
        renderCell: ({ row }) => <Chip size="small" variant="outlined" label={providerLabel(row.provider)} />,
      },
      {
        field: "controller_name",
        headerName: "Device",
        flex: 1,
        minWidth: 150,
        filter: { value: (row) => row.controller_id ?? NOT_PLACED, options: devices },
        valueGetter: (_value, row) => row.controller_name ?? "Not placed",
      },
      ...(showWorkspace
        ? [
            {
              field: "workspace_name",
              headerName: "Workspace",
              width: 150,
              filter: { value: (row: ManagedAgentTableRow) => row.workspace_name ?? "", options: workspaces },
            } satisfies TableColumn<ManagedAgentTableRow>,
          ]
        : []),
      {
        field: "desired_state",
        headerName: "Wanted",
        width: 110,
        renderCell: ({ row }) => <Chip size="small" variant="outlined" label={row.desired_state} />,
      },
      {
        field: "process",
        headerName: "Actual",
        width: 200,
        valueGetter: (_value, row) => actualState(row, agentDeviceRest(row, restOf))?.label ?? "",
        renderCell: ({ row }) => {
          const actual = actualState(row, agentDeviceRest(row, restOf));
          if (actual === null) return EM_DASH;
          return (
            <Stack direction="row" spacing={0.5} sx={{ alignItems: "center", height: "100%", overflow: "hidden" }}>
              <Tooltip title={actual.detail}>
                <Chip size="small" color={actual.color} label={actual.label} />
              </Tooltip>
              {stillUpdating(row) && (
                <Tooltip title="Its device hasn't applied the latest change to this agent yet.">
                  <Chip size="small" variant="outlined" label="updating" />
                </Tooltip>
              )}
            </Stack>
          );
        },
      },
      {
        field: "actions",
        headerName: "",
        width: 56,
        sortable: false,
        disableColumnMenu: true,
        renderCell: ({ row, tabIndex }) => (
          <RowActionsMenu
            label={`Actions for ${row.display_name ?? row.name}`}
            actions={actionsFor(row)}
            tabIndex={tabIndex}
          />
        ),
      },
    ];
  }, [rows, restOf, showOwner, showWorkspace, providerLabel, actionsFor]);

  const selectFilters = useMemo<SelectFilter[]>(
    () => [
      ...(showWorkspace ? [{ field: "workspace_name", label: "Workspace", allLabel: "All workspaces" }] : []),
      ...(showOwner ? [{ field: "name", label: "Owner", allLabel: "All owners" }] : []),
      { field: "controller_name", label: "Device", allLabel: "All devices" },
      { field: "provider", label: "Provider", allLabel: "All providers" },
    ],
    [showOwner, showWorkspace],
  );

  const search = useMemo(
    () => ({
      label: "Search agents",
      text: (row: ManagedAgentTableRow) =>
        [row.name, row.display_name ?? "", row.owner_name, row.controller_name ?? "", row.workspace_name ?? ""].join(" "),
    }),
    [],
  );

  // Empty, the table keeps its headers and says why inside them.
  return (
    <DataTable
      rows={rows}
      columns={columns}
      emptyState={emptyState}
      height={TABLE_CHROME + ROW * Math.max(1, Math.min(rows.length, PAGE_SIZE))}
      pageSize={PAGE_SIZE}
      noun={{ one: "managed agent", other: "managed agents" }}
      search={search}
      selectFilters={selectFilters}
      initialSort={{ field: "name", sort: "asc" }}
      pinnedRight={PINNED}
    />
  );
}
