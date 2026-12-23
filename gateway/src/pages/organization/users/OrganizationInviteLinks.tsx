import { Unlink } from "lucide-react";
import { Alert, Chip, CircularProgress, FormControlLabel, Stack, Switch, Typography } from "@mui/material";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ConfirmDialog from "../../../components/ConfirmDialog";
import DataTable, { type TableColumn, TableEmptyState } from "../../../components/DataTable";
import RowActionsMenu from "../../../components/RowActionsMenu";
import type { OrganizationInviteLink } from "@switch-console/switch-client/contracts/workspace";
import { workspaceClient } from "../../../data/clients";
import { formatDate, formatDateTime } from "../../../theme/format";
import { RECENTLY_EXPIRED_MS } from "../../workspace/InviteLinksSection";

type Status = "Active" | "Used up" | "Revoked" | "Expired";

export function inviteLinkStatus(link: OrganizationInviteLink, now: number): Status {
  if (link.revoked_at !== null) return "Revoked";
  if (new Date(link.expires_at).getTime() <= now) return "Expired";
  if (link.uses_remaining <= 0) return "Used up";
  return "Active";
}

/** Shown without "Show ended": live links, and ones that ended in the last
 * 30 days. */
function shownByDefault(link: OrganizationInviteLink, now: number): boolean {
  if (inviteLinkStatus(link, now) === "Active") return true;
  const ended = link.revoked_at ?? link.expires_at;
  return new Date(ended).getTime() > now - RECENTLY_EXPIRED_MS;
}

const PINNED_ACTIONS = ["actions"];

/** The invite links made for an organization whose members come from its
 * account settings (WorkOS): each adds whoever opens it as a Member, until
 * it expires, runs out of uses or is revoked here. Its token was shown once,
 * when it was made, so the list has none. Read again when `version`
 * changes, after one is made. */
export default function OrganizationInviteLinks({ version }: { version: number }) {
  const [links, setLinks] = useState<OrganizationInviteLink[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const latest = useRef(0);
  const reload = useCallback(async () => {
    const mine = ++latest.current;
    try {
      const read = await workspaceClient.organizationInviteLinks();
      if (mine !== latest.current) return;
      setLinks(read);
      setLoadError(null);
    } catch (err) {
      if (mine !== latest.current) return;
      setLoadError(err instanceof Error ? err.message : "Couldn't read the invite links.");
    }
  }, []);
  useEffect(() => {
    void reload();
  }, [reload, version]);

  const [showEnded, setShowEnded] = useState(false);
  const [revoking, setRevoking] = useState<OrganizationInviteLink | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  const revoke = useCallback(
    async (link: OrganizationInviteLink) => {
      setError(null);
      setNotice(null);
      await workspaceClient.revokeOrganizationInviteLink(link.id);
      setNotice("Invite link revoked. It no longer lets anyone join.");
      await reload();
    },
    [reload],
  );

  const rows = useMemo(
    () =>
      (links ?? [])
        .filter((link) => showEnded || shownByDefault(link, now))
        .sort((a, b) => b.created_at.localeCompare(a.created_at)),
    [links, showEnded, now],
  );

  const columns = useMemo<TableColumn<OrganizationInviteLink>[]>(
    () => [
      {
        field: "created_by_name",
        headerName: "Made by",
        flex: 1,
        minWidth: 160,
        valueGetter: (_value, row) => row.created_by_name ?? "A deleted account",
      },
      {
        field: "allowed_domains",
        headerName: "For",
        flex: 1,
        minWidth: 160,
        valueGetter: (_value, row) =>
          row.allowed_domains?.length ? row.allowed_domains.join(", ") : "Any email",
      },
      {
        field: "status",
        headerName: "Status",
        width: 110,
        valueGetter: (_value, row) => inviteLinkStatus(row, now),
        renderCell: ({ row }) => {
          const status = inviteLinkStatus(row, now);
          return (
            <Chip label={status} size="small" color={status === "Active" ? "success" : "default"} />
          );
        },
      },
      { field: "uses_remaining", headerName: "Uses left", width: 100 },
      {
        field: "expires_at",
        headerName: "Expires",
        width: 110,
        valueFormatter: (value) => formatDate(value as string),
      },
      {
        field: "created_at",
        headerName: "Created",
        width: 180,
        valueFormatter: (value) => formatDateTime(value as string),
      },
      {
        field: "actions",
        headerName: "",
        width: 64,
        sortable: false,
        disableColumnMenu: true,
        renderCell: ({ row, tabIndex }) => (
          <RowActionsMenu
            label="Actions for the invite link"
            actions={
              inviteLinkStatus(row, now) === "Active"
                ? [
                    {
                      label: "Revoke link",
                      icon: <Unlink size={18} />,
                      destructive: true,
                      onClick: () => setRevoking(row),
                    },
                  ]
                : []
            }
            tabIndex={tabIndex}
          />
        ),
      },
    ],
    [now],
  );

  const shown = error ?? loadError;
  return (
    <Stack spacing={1.5}>
      <Stack direction="row" sx={{ alignItems: "flex-end", justifyContent: "space-between" }}>
        <Stack spacing={0.5}>
          <Typography variant="h6">Invite links</Typography>
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            Links that let several people join as Members. Admins are emailed each time someone
            joins.
          </Typography>
        </Stack>
        <FormControlLabel
          control={<Switch checked={showEnded} onChange={(e) => setShowEnded(e.target.checked)} />}
          label="Show ended"
          sx={{ mr: 0, flexShrink: 0, whiteSpace: "nowrap" }}
        />
      </Stack>
      {shown !== null && (
        <Alert severity="error" onClose={error !== null ? () => setError(null) : undefined}>
          {shown}
        </Alert>
      )}
      {notice !== null && (
        <Alert severity="success" onClose={() => setNotice(null)}>
          {notice}
        </Alert>
      )}
      {links === null ? (
        loadError === null && <CircularProgress aria-label="Reading the invite links" />
      ) : (
        <DataTable
          rows={rows}
          columns={columns}
          pinnedRight={PINNED_ACTIONS}
          emptyState={
            <TableEmptyState title={showEnded ? "No invite links yet" : "No active invite links"}>
              Choose Invite users to make one.
            </TableEmptyState>
          }
          height={360}
          pageSize={25}
        />
      )}
      {revoking !== null && (
        <ConfirmDialog
          open
          title="Revoke this invite link?"
          description="It stops letting anyone join at once. People who already joined stay; remove them from the users above."
          confirmLabel="Revoke"
          tone="destructive"
          onConfirm={() => revoke(revoking)}
          onClose={() => setRevoking(null)}
        />
      )}
    </Stack>
  );
}
