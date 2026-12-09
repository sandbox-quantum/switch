import { CirclePlus, Pencil, Trash2 } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  IconButton,
  LinearProgress,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import type { GridColDef } from "@mui/x-data-grid";
import { useCallback, useMemo, useState } from "react";
import DataTable, { TableEmptyState } from "../../components/DataTable";
import PageHeader from "../../components/PageHeader";
import { type Budget, type CurrentTenant, type UsageTotal, deleteBudget } from "../../data/api";
import { useBudgets, useCurrentTenant, useUsage } from "../../data/hooks";
import { formatDateTime } from "../../theme/format";
import BudgetDialog from "./BudgetDialog";
import { formatAmount, formatPeriod, metricLabel } from "./usageFormat";

const WINDOWS = [
  { label: "Last 24 hours", hours: 24 },
  { label: "Last 7 days", hours: 24 * 7 },
  { label: "Last 30 days", hours: 24 * 30 },
];

type UsageRow = UsageTotal & { id: string };

/** The workspace's usage and budgets. The route admits its admins only. */
export default function UsagePage() {
  const { data: tenant, loading, error } = useCurrentTenant();

  if (loading) return <CircularProgress />;
  if (error || !tenant) {
    return <Alert severity="error">Could not load the current workspace.</Alert>;
  }
  return <WorkspaceUsage tenant={tenant} />;
}

function WorkspaceUsage({ tenant }: { tenant: CurrentTenant }) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", flexGrow: 1, minHeight: 0, gap: 3 }}>
      <Box>
        <Typography variant="h5">Usage &amp; budget</Typography>
        <Typography
          variant="body2"
          sx={{
            color: "text.secondary",
            mt: 1
          }}>
          What {tenant.name} uses, and the budgets that limit its agents.
        </Typography>
      </Box>
      <BudgetsSection tenantId={tenant.id} />
      <UsageSection tenantId={tenant.id} />
    </Box>
  );
}

function BudgetsSection({ tenantId }: { tenantId: string }) {
  const { data: budgets, loading, error, refetch } = useBudgets(tenantId);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState<Budget | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<Budget | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);

  const openEditor = useCallback((budget: Budget | null) => {
    setEditing(budget);
    setDialogOpen(true);
  }, []);

  const handleDelete = useCallback(async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    setDeleteError(null);
    try {
      await deleteBudget(tenantId, deleteTarget.id);
      setDeleteTarget(null);
      refetch();
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : "Failed to remove the budget.");
    } finally {
      setDeleting(false);
    }
  }, [tenantId, deleteTarget, refetch]);

  const columns = useMemo<GridColDef<Budget>[]>(
    () => [
      {
        field: "agent_name",
        headerName: "Applies to",
        flex: 1,
        minWidth: 180,
        valueGetter: (_value, row) =>
          row.agent_id === null ? "Every agent" : (row.agent_name ?? row.agent_id),
      },
      {
        field: "metric",
        headerName: "Metric",
        width: 170,
        valueFormatter: (value) => metricLabel(value),
      },
      {
        field: "model",
        headerName: "Model",
        width: 160,
        valueFormatter: (value: string) => value || "Every model",
      },
      {
        field: "spent",
        headerName: "Spent this period",
        flex: 1,
        minWidth: 220,
        sortable: false,
        renderCell: ({ row }) => (
          <Stack
            spacing={0.5}
            sx={{
              justifyContent: "center",
              height: "100%"
            }}>
            <Typography variant="body2">
              {formatAmount(row.spent)} of {formatAmount(row.amount_limit)} per{" "}
              {formatPeriod(row.period_hours)}
            </Typography>
            <LinearProgress
              variant="determinate"
              value={Math.min(100, (row.spent / row.amount_limit) * 100)}
              color={row.exhausted ? "error" : "primary"}
            />
          </Stack>
        ),
      },
      {
        field: "resets_at",
        headerName: "Resets",
        width: 180,
        valueFormatter: (value: string) => formatDateTime(value),
      },
      {
        field: "exhausted",
        headerName: "Status",
        width: 120,
        renderCell: ({ row }) =>
          row.exhausted ? (
            <Chip size="small" color="error" label="Reached" />
          ) : (
            <Chip size="small" variant="outlined" label="Within" />
          ),
      },
      {
        field: "actions",
        headerName: "",
        width: 100,
        sortable: false,
        filterable: false,
        renderCell: ({ row }) => (
          <>
            <Tooltip title="Edit">
              <IconButton size="small" onClick={() => openEditor(row)}>
                <Pencil size={18} />
              </IconButton>
            </Tooltip>
            <Tooltip title="Remove">
              <IconButton size="small" onClick={() => setDeleteTarget(row)}>
                <Trash2 size={18} />
              </IconButton>
            </Tooltip>
          </>
        ),
      },
    ],
    [openEditor],
  );

  return (
    <Box>
      <PageHeader
        sx={{ mb: 1 }}
        title={
          <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
            Budgets
          </Typography>
        }
        description={
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            A budget is a soft limit. An agent that reaches one takes no new work until it
            resets, but work it already started finishes and can go past the limit. People are
            never stopped. No budget means no limit.
          </Typography>
        }
        actions={
          <Button variant="contained" startIcon={<CirclePlus size="1em" />} onClick={() => openEditor(null)}>
            Add budget
          </Button>
        }
      />
      {loading ? (
        <CircularProgress />
      ) : error ? (
        <Alert severity="error">Could not load budgets.</Alert>
      ) : (
        <Box
          sx={{ display: "flex", flexDirection: "column", height: Math.min(420, 108 + Math.max(1, budgets?.length ?? 0) * 56) }}
        >
          <DataTable
            rows={budgets ?? []}
            columns={columns}
            fillHeight
            pageSize={10}
            emptyState={
              <TableEmptyState title="No budgets">
                Without one, there is no limit on what agents spend.
              </TableEmptyState>
            }
          />
        </Box>
      )}

      <BudgetDialog
        tenantId={tenantId}
        budget={editing}
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        onSaved={refetch}
      />

      <Dialog open={!!deleteTarget} onClose={() => setDeleteTarget(null)}>
        <DialogTitle>Remove budget</DialogTitle>
        <DialogContent>
          {deleteError && (
            <Alert severity="error" sx={{ mb: 2 }}>
              {deleteError}
            </Alert>
          )}
          <DialogContentText>
            Remove the {deleteTarget ? metricLabel(deleteTarget.metric).toLowerCase() : ""} budget
            for {deleteTarget?.agent_id === null ? "every agent" : deleteTarget?.agent_name}? What
            it covers will no longer be limited.
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDeleteTarget(null)}>Cancel</Button>
          <Button
            color="error"
            variant="contained"
            onClick={handleDelete}
            disabled={deleting}
            startIcon={deleting ? <CircularProgress size={16} /> : undefined}
          >
            Remove
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}

function UsageSection({ tenantId }: { tenantId: string }) {
  const [windowHours, setWindowHours] = useState(WINDOWS[0].hours);
  const [since, until] = useMemo(() => {
    const end = new Date();
    return [new Date(end.getTime() - windowHours * 3600 * 1000), end];
  }, [windowHours]);
  const { data: totals, loading, error } = useUsage(tenantId, since, until);

  const rows = useMemo<UsageRow[]>(
    () =>
      (totals ?? []).map((t) => ({ ...t, id: `${t.metric}:${t.client_id}:${t.model}` })),
    [totals],
  );

  const columns = useMemo<GridColDef<UsageRow>[]>(
    () => [
      {
        field: "client_name",
        headerName: "Consumer",
        flex: 1,
        minWidth: 200,
        valueGetter: (_value, row) => row.client_name ?? `Deleted (${row.client_id})`,
      },
      {
        field: "client_type",
        headerName: "Kind",
        width: 120,
        valueFormatter: (value: string | null) => value ?? "—",
      },
      {
        field: "metric",
        headerName: "Metric",
        width: 180,
        valueFormatter: (value) => metricLabel(value),
      },
      {
        field: "model",
        headerName: "Model",
        width: 180,
        valueFormatter: (value: string) => value || "—",
      },
      {
        field: "amount",
        headerName: "Amount",
        type: "number",
        width: 140,
        valueFormatter: (value: number) => formatAmount(value),
      },
    ],
    [],
  );

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flexGrow: 1, minHeight: 320 }}>
      <PageHeader
        sx={{ mb: 1 }}
        title={
          <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
            What was spent
          </Typography>
        }
        description={
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            Counted in whole hours. Tokens appear only for sessions that report them.
          </Typography>
        }
        actions={
          <TextField
            select
            size="small"
            value={windowHours}
            onChange={(e) => setWindowHours(Number(e.target.value))}
            slotProps={{ htmlInput: { "aria-label": "Period" } }}
            sx={{ width: 200, flexShrink: 0 }}
          >
            {WINDOWS.map((w) => (
              <MenuItem key={w.hours} value={w.hours}>
                {w.label}
              </MenuItem>
            ))}
          </TextField>
        }
      />
      {loading ? (
        <CircularProgress />
      ) : error ? (
        <Alert severity="error">Could not load usage.</Alert>
      ) : (
        <DataTable
          rows={rows}
          columns={columns}
          fillHeight
          pageSize={25}
          emptyState={
            <TableEmptyState title="Nothing spent in this period">
              What agents spend shows up here as they take turns.
            </TableEmptyState>
          }
        />
      )}
    </Box>
  );
}
