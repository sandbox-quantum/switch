import LinkOffOutlined from "@mui/icons-material/LinkOffOutlined";
import { Alert, Chip, CircularProgress, FormControlLabel, Stack, Switch, Typography } from "@mui/material";
import { useCallback, useEffect, useMemo, useState } from "react";
import ConfirmDialog from "../../components/ConfirmDialog";
import DataTable, { type TableColumn, TableEmptyState } from "../../components/DataTable";
import RowActionsMenu from "../../components/RowActionsMenu";
import {
  type Invitation,
  type Member,
  fetchCurrentOrganization,
  fetchInvitations,
  revokeInvitation,
} from "../../data/api";
import { EM_DASH, formatDate, formatDateTime } from "../../theme/format";
import { useInvitationCreated } from "./invitationEvents";
import { workspaceRoleLabel } from "./roles";
import { useLoad } from "./useLoad";

type LinkStatus = "Active" | "Revoked" | "Expired" | "Used";

export function invitationStatus(inv: Invitation, now: number): LinkStatus {
  if (inv.revoked_at) return "Revoked";
  if (new Date(inv.expires_at).getTime() <= now) return "Expired";
  if (inv.uses_remaining <= 0) return "Used";
  return "Active";
}

/** What to call a status: an e-mail invite that was used was accepted, a
 * shareable link that was used ran out of uses. */
export function statusLabel(inv: Invitation, now: number): string {
  const status = invitationStatus(inv, now);
  if (status !== "Used") return status;
  return inv.email === null ? "Used up" : "Accepted";
}

/** What the invite is, in the words of its actions. */
function kindOf(inv: Invitation): "invite" | "link" {
  return inv.email === null ? "link" : "invite";
}

const PINNED_ACTIONS = ["actions"];

interface Props {
  tenantId: string;
  inOrganization: boolean;
  /** The roster, to name who made each link; null until it has loaded, or
   * when it could not be. */
  members: Member[] | null;
}

/** The workspace's invitations, e-mail invites and shareable links alike:
 * the active ones, newest first, each revocable; the ended ones on request. A
 * token is shown once, when it is made, so nothing here can show it again.
 * Only an active one can be revoked: the server refuses one that has ended. */
export default function InviteLinksSection({ tenantId, inOrganization, members }: Props) {
  const load = useCallback(() => fetchInvitations(tenantId), [tenantId]);
  const { data: invitations, error, loading, refetch } = useLoad(load);
  useInvitationCreated(refetch);
  // Whether only people already in the organization can accept: where its
  // members come from its account settings, Switch can't add anyone new.
  const loadOrganization = useCallback(
    () => (inOrganization ? fetchCurrentOrganization() : Promise.resolve(null)),
    [inOrganization],
  );
  const { data: organization, error: organizationError } = useLoad(loadOrganization);
  const [showEnded, setShowEnded] = useState(false);
  const [revoking, setRevoking] = useState<Invitation | null>(null);
  // Re-evaluated on a timer so a link that expires while the page is open
  // stops showing as active.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  const names = useMemo(
    () => (members === null ? null : new Map(members.map((m) => [m.user_id, m.name]))),
    [members],
  );
  const rows = useMemo(
    () =>
      (invitations ?? [])
        .filter((inv) => showEnded || invitationStatus(inv, now) === "Active")
        .sort((a, b) => b.created_at.localeCompare(a.created_at)),
    [invitations, showEnded, now],
  );

  const columns = useMemo<TableColumn<Invitation>[]>(
    () => [
      {
        field: "email",
        headerName: "For",
        flex: 1,
        minWidth: 200,
        valueFormatter: (value) => (value as string | null) ?? "Shareable link",
      },
      {
        field: "role",
        headerName: "Role",
        width: 160,
        valueFormatter: (value) => workspaceRoleLabel(value as Invitation["role"]),
      },
      ...(showEnded
        ? [
            {
              field: "status",
              headerName: "Status",
              width: 110,
              valueGetter: (_value, row) => statusLabel(row, now),
              renderCell: ({ row }) => {
                const label = statusLabel(row, now);
                return invitationStatus(row, now) === "Active" ? (
                  <Chip label={label} size="small" color="success" />
                ) : (
                  <Chip label={label} size="small" />
                );
              },
            } satisfies TableColumn<Invitation>,
          ]
        : []),
      {
        field: "uses_remaining",
        headerName: "Uses left",
        width: 100,
        // An e-mail invite is for one person: its uses say nothing more.
        valueGetter: (value, row) => (row.email === null ? (value as number) : EM_DASH),
      },
      {
        field: "expires_at",
        headerName: "Expires",
        width: 130,
        valueFormatter: (value) => formatDate(value as string),
      },
      {
        // To the minute: it is how one shareable link is told from another
        // with the same role and expiry.
        field: "created_at",
        headerName: "Created",
        width: 170,
        valueFormatter: (value) => formatDateTime(value as string),
      },
      {
        field: "created_by",
        headerName: "Created by",
        width: 180,
        // Not known until the roster is: "no longer here" would be a guess.
        valueGetter: (value) =>
          names === null ? EM_DASH : (names.get(value as string) ?? "Someone no longer here"),
      },
      {
        field: "actions",
        headerName: "",
        width: 64,
        sortable: false,
        disableColumnMenu: true,
        renderCell: ({ row, tabIndex }) => (
          <RowActionsMenu
            label={`Actions for ${row.email === null ? "the shareable link" : `the invite for ${row.email}`}`}
            actions={
              invitationStatus(row, now) === "Active"
                ? [
                    {
                      label: kindOf(row) === "link" ? "Revoke link" : "Revoke invite",
                      icon: <LinkOffOutlined fontSize="small" />,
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
    [names, now, showEnded],
  );

  const revoke = async (invitation: Invitation) => {
    await revokeInvitation(tenantId, invitation.id);
    await refetch();
  };

  return (
    <Stack spacing={1.5}>
      <Stack direction="row" sx={{ alignItems: "flex-end", justifyContent: "space-between" }}>
        <Stack spacing={0.5}>
          <Typography variant="h6">Invitations</Typography>
          <Typography variant="body2" color="text.secondary">
            E-mail invites and shareable links, until they expire. Revoke one to stop it working.
            A link is shown only when it's created.
          </Typography>
        </Stack>
        <FormControlLabel
          control={<Switch checked={showEnded} onChange={(e) => setShowEnded(e.target.checked)} />}
          label="Show ended"
          sx={{ mr: 0 }}
        />
      </Stack>
      {organization?.members_from_directory && (
        <Alert severity="info">
          This organization's users come from your organization's account settings, so only
          people already in the organization can accept an invitation. Add anyone new there
          first.
        </Alert>
      )}
      {organizationError && (
        <Alert severity="warning">
          Could not check who can accept an invitation here: {organizationError}
        </Alert>
      )}
      {error && <Alert severity="error">{error}</Alert>}
      {loading ? (
        <CircularProgress />
      ) : error !== null && rows.length === 0 ? null : (
        <DataTable
          rows={rows}
          columns={columns}
          pinnedRight={PINNED_ACTIONS}
          emptyState={
            <TableEmptyState title={showEnded ? "No invitations yet" : "No active invitations"}>
              Invite users to send invites or make a shareable link.
            </TableEmptyState>
          }
          height={480}
          pageSize={25}
        />
      )}
      {revoking !== null && (
        <ConfirmDialog
          open
          title={kindOf(revoking) === "link" ? "Revoke this shareable link?" : `Revoke the invite for ${revoking.email}?`}
          description={
            kindOf(revoking) === "link"
              ? "It stops working at once. Anyone who has already joined with it stays."
              : "Its link stops working at once. You can invite them again later."
          }
          confirmLabel="Revoke"
          tone="destructive"
          onConfirm={() => revoke(revoking)}
          onClose={() => setRevoking(null)}
        />
      )}
    </Stack>
  );
}
