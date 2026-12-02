import { Send, Unlink } from "lucide-react";
import {
  Alert,
  Button,
  Chip,
  CircularProgress,
  FormControlLabel,
  Stack,
  Switch,
  Typography,
} from "@mui/material";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ConfirmDialog from "../../../components/ConfirmDialog";
import DataTable, { type TableColumn, TableEmptyState } from "../../../components/DataTable";
import RowActionsMenu from "../../../components/RowActionsMenu";
import {
  type OrganizationInvitation,
  fetchOrganizationInvitations,
  inviteToOrganization,
  needsOrganizationSignIn,
  organizationSignInUrl,
  organizationToSignInTo,
  resendOrganizationInvitation,
  revokeOrganizationInvitation,
} from "../../../data/api";
import { formatDate, formatDateTime } from "../../../theme/format";
import { RECENTLY_EXPIRED_MS } from "../../workspace/InviteLinksSection";
import { DIRECTORY_ROLE_LABELS } from "./directoryRoles";

type Status = "Active" | "Accepted" | "Revoked" | "Expired";

/** The account settings' own state, in the words of the workspace list. A
 * pending one past its expiry is expired, whatever it was last read as. */
export function directoryInvitationStatus(inv: OrganizationInvitation, now: number): Status {
  if (inv.state === "accepted") return "Accepted";
  if (inv.state === "revoked") return "Revoked";
  if (inv.state === "expired" || new Date(inv.expires_at).getTime() <= now) return "Expired";
  return "Active";
}

/** A lapsed invitation that went to the same address again since has
 * nothing left to do in the default view. */
function superseded(inv: OrganizationInvitation, all: OrganizationInvitation[]): boolean {
  const email = inv.email.toLowerCase();
  return all.some((o) => o.email.toLowerCase() === email && o.created_at > inv.created_at);
}

/** Shown without "Show ended": pending invitations, and ones that expired in
 * the last 30 days, which are the ones someone may want to resend. */
function shownByDefault(
  inv: OrganizationInvitation,
  all: OrganizationInvitation[],
  now: number,
): boolean {
  const status = directoryInvitationStatus(inv, now);
  if (status === "Active") return true;
  return (
    status === "Expired" &&
    new Date(inv.expires_at).getTime() > now - RECENTLY_EXPIRED_MS &&
    !superseded(inv, all)
  );
}

const PINNED_ACTIONS = ["actions"];

/** What went wrong, and, where the admin's sign-in to the organization's
 * account has to be done again, which organization to sign in to. */
type Failure = { message: string; signInTo?: string | null };

function failure(err: unknown): Failure {
  const message = err instanceof Error ? err.message : "The request failed";
  return needsOrganizationSignIn(err)
    ? { message, signInTo: organizationToSignInTo(err) }
    : { message };
}

/** The invitations to an organization whose members come from its account
 * settings (WorkOS), as they have them, in the same shape as a workspace's:
 * pending ones and those that expired in the last 30 days, the rest on
 * request. A pending one can be sent again or revoked; an expired one is
 * resent as a new invitation to the same address and role. Read again when
 * `version` changes, after invitations are sent. */
export default function OrganizationInvitations({ version }: { version: number }) {
  const [invitations, setInvitations] = useState<OrganizationInvitation[] | null>(null);
  const [loadError, setLoadError] = useState<Failure | null>(null);
  // Not useLoad: reading the invitations can ask for the admin's sign-in to
  // the organization, and the Sign in button needs it from the error itself.
  // Only the latest read is kept: two in flight can answer out of order.
  const latest = useRef(0);
  const reload = useCallback(async () => {
    const mine = ++latest.current;
    try {
      const read = await fetchOrganizationInvitations();
      if (mine !== latest.current) return;
      setInvitations(read);
      setLoadError(null);
    } catch (err) {
      if (mine !== latest.current) return;
      setLoadError(failure(err));
    }
  }, []);
  useEffect(() => {
    void reload();
  }, [reload, version]);
  const [showEnded, setShowEnded] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<Failure | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [revoking, setRevoking] = useState<OrganizationInvitation | null>(null);
  // Re-evaluated on a timer so one that expires while the page is open stops
  // showing as active.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  const resend = useCallback(
    async (invitation: OrganizationInvitation) => {
      setBusy(invitation.id);
      setError(null);
      setNotice(null);
      try {
        // The account settings resend only a pending invitation; a lapsed one
        // is made again.
        if (directoryInvitationStatus(invitation, Date.now()) === "Active")
          await resendOrganizationInvitation(invitation.id);
        else await inviteToOrganization(invitation.email, invitation.role);
        setNotice(`Invitation sent to ${invitation.email} again.`);
        await reload();
      } catch (err) {
        setError(failure(err));
      } finally {
        setBusy(null);
      }
    },
    [reload],
  );

  // Rejects on a refusal, so the confirmation shows it and stays open. A
  // sign-in the organization asks for closes it instead: the page offers the
  // sign-in, and nothing was revoked.
  const revoke = async (invitation: OrganizationInvitation) => {
    setError(null);
    setNotice(null);
    try {
      await revokeOrganizationInvitation(invitation.id);
    } catch (err) {
      if (!needsOrganizationSignIn(err)) throw err;
      setError(failure(err));
      return;
    }
    setNotice(`Invitation to ${invitation.email} revoked.`);
    await reload();
  };

  const rows = useMemo(() => {
    const all = invitations ?? [];
    return all
      .filter((inv) => showEnded || shownByDefault(inv, all, now))
      .sort((a, b) => b.created_at.localeCompare(a.created_at));
  }, [invitations, showEnded, now]);

  const columns = useMemo<TableColumn<OrganizationInvitation>[]>(
    () => [
      { field: "email", headerName: "For", flex: 1, minWidth: 200 },
      {
        field: "role",
        headerName: "Role",
        width: 130,
        valueFormatter: (value) => DIRECTORY_ROLE_LABELS[value as OrganizationInvitation["role"]],
      },
      {
        field: "state",
        headerName: "Status",
        width: 110,
        valueGetter: (_value, row) => directoryInvitationStatus(row, now),
        renderCell: ({ row }) => {
          const status = directoryInvitationStatus(row, now);
          return status === "Active" ? (
            <Chip label={status} size="small" color="success" />
          ) : (
            <Chip label={status} size="small" />
          );
        },
      },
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
        renderCell: ({ row, tabIndex }) => {
          const status = directoryInvitationStatus(row, now);
          return (
            <RowActionsMenu
              label={`Actions for the invite for ${row.email}`}
              actions={[
                ...(status === "Active" || status === "Expired"
                  ? [
                      {
                        label: busy === row.id ? "Resending…" : "Resend invite",
                        icon: <Send size={18} />,
                        disabledReason: busy !== null ? "Another invite is being resent." : null,
                        onClick: () => void resend(row),
                      },
                    ]
                  : []),
                ...(status === "Active"
                  ? [
                      {
                        label: "Revoke invite",
                        icon: <Unlink size={18} />,
                        destructive: true,
                        onClick: () => setRevoking(row),
                      },
                    ]
                  : []),
              ]}
              tabIndex={tabIndex}
            />
          );
        },
      },
    ],
    [now, busy, resend],
  );

  const shown = error ?? loadError;

  return (
    <Stack spacing={1.5}>
      <Stack direction="row" sx={{ alignItems: "flex-end", justifyContent: "space-between" }}>
        <Stack spacing={0.5}>
          <Typography variant="h6">Invitations</Typography>
          <Typography variant="body2" color="text.secondary">
            Pending invites, plus ones that expired in the last 30 days.
          </Typography>
        </Stack>
        <FormControlLabel
          control={<Switch checked={showEnded} onChange={(e) => setShowEnded(e.target.checked)} />}
          label="Show ended"
          sx={{ mr: 0, flexShrink: 0, whiteSpace: "nowrap" }}
        />
      </Stack>
      {shown !== null && (
        <Alert
          severity="error"
          onClose={error !== null ? () => setError(null) : undefined}
          action={
            shown.signInTo !== undefined && (
              <Button
                color="inherit"
                size="small"
                href={organizationSignInUrl(window.location.pathname, shown.signInTo)}
              >
                Sign in
              </Button>
            )
          }
        >
          {shown.message}
        </Alert>
      )}
      {notice !== null && (
        <Alert severity="success" onClose={() => setNotice(null)}>
          {notice}
        </Alert>
      )}
      {invitations === null ? (
        loadError === null && <CircularProgress />
      ) : (
        <DataTable
          rows={rows}
          columns={columns}
          pinnedRight={PINNED_ACTIONS}
          emptyState={
            <TableEmptyState title={showEnded ? "No invitations yet" : "No active invitations"}>
              Invite users to send them an invitation.
            </TableEmptyState>
          }
          height={480}
          pageSize={25}
        />
      )}
      {revoking !== null && (
        <ConfirmDialog
          open
          title={`Revoke the invite for ${revoking.email}?`}
          description="Its link stops working at once. You can invite them again later."
          confirmLabel="Revoke"
          tone="destructive"
          onConfirm={() => revoke(revoking)}
          onClose={() => setRevoking(null)}
        />
      )}
    </Stack>
  );
}
