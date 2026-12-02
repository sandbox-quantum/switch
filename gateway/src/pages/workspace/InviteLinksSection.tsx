import LinkOffOutlined from "@mui/icons-material/LinkOffOutlined";
import SendOutlined from "@mui/icons-material/SendOutlined";
import {
  Alert,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  Stack,
  Switch,
  Typography,
} from "@mui/material";
import { useCallback, useEffect, useMemo, useState } from "react";
import ConfirmDialog from "../../components/ConfirmDialog";
import DataTable, { type TableColumn, TableEmptyState } from "../../components/DataTable";
import RowActionsMenu from "../../components/RowActionsMenu";
import {
  type CreatedInvitation,
  type Invitation,
  type Member,
  createInvitation,
  fetchCurrentOrganization,
  fetchInvitations,
  revokeInvitation,
} from "../../data/api";
import { inviteUrl } from "../../data/sessionState";
import { EM_DASH, formatDate, formatDateTime } from "../../theme/format";
import { CopyLinkButton, CopyableLink, ShownOnceNote, linkSummary } from "./CreateInvitationDialog";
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

/** How long an e-mail invite that lapsed stays in the list, to be resent. */
export const RECENTLY_EXPIRED_MS = 30 * 24 * 60 * 60 * 1000;

/** Shown without "Show ended": what is still live, and e-mail invites that
 * expired in the last 30 days, which are the ones someone may want to resend. */
export function shownByDefault(inv: Invitation, now: number): boolean {
  const status = invitationStatus(inv, now);
  if (status === "Active") return true;
  return (
    status === "Expired" &&
    inv.email !== null &&
    new Date(inv.expires_at).getTime() > now - RECENTLY_EXPIRED_MS
  );
}

/** Whether a newer invite went to the same address since: a lapsed invite
 * that was resent has nothing left to do in the default view. */
export function superseded(inv: Invitation, all: Invitation[]): boolean {
  if (inv.email === null) return false;
  const email = inv.email.toLowerCase();
  return all.some(
    (other) => other.email?.toLowerCase() === email && other.created_at > inv.created_at,
  );
}

/** Whether the invite can be sent again: an e-mail invite, live or lapsed. A
 * revoked one was stopped on purpose, an accepted one has done its job. */
function resendable(inv: Invitation, now: number): boolean {
  const status = invitationStatus(inv, now);
  return inv.email !== null && (status === "Active" || status === "Expired");
}

/** An e-mail invite lasts a week and works once, as one made in the dialog. */
const EMAIL_INVITE = { expires_in_hours: 24 * 7, uses_remaining: 1 } as const;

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
  const [resending, setResending] = useState<string | null>(null);
  const [resent, setResent] = useState<CreatedInvitation | null>(null);
  const [resendError, setResendError] = useState<string | null>(null);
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
        .filter((inv) => showEnded || (shownByDefault(inv, now) && !superseded(inv, invitations ?? [])))
        .sort((a, b) => b.created_at.localeCompare(a.created_at)),
    [invitations, showEnded, now],
  );

  const columns = useMemo<TableColumn<Invitation>[]>(
    () => [
      {
        field: "email",
        headerName: "For",
        flex: 1,
        minWidth: 180,
        valueFormatter: (value) => (value as string | null) ?? "Shareable link",
      },
      {
        field: "role",
        headerName: "Role",
        width: 130,
        valueFormatter: (value) => workspaceRoleLabel(value as Invitation["role"]),
      },
      {
        field: "status",
        headerName: "Status",
        width: 100,
        valueGetter: (_value, row) => statusLabel(row, now),
        renderCell: ({ row }) => {
          const label = statusLabel(row, now);
          return invitationStatus(row, now) === "Active" ? (
            <Chip label={label} size="small" color="success" />
          ) : (
            <Chip label={label} size="small" />
          );
        },
      },
      {
        field: "uses_remaining",
        headerName: "Uses left",
        width: 90,
        // An e-mail invite is for one person: its uses say nothing more.
        valueGetter: (value, row) => (row.email === null ? (value as number) : EM_DASH),
      },
      {
        field: "expires_at",
        headerName: "Expires",
        width: 110,
        valueFormatter: (value) => formatDate(value as string),
      },
      {
        // To the minute: it is how one shareable link is told from another
        // with the same role and expiry.
        field: "created_at",
        headerName: "Created",
        width: 180,
        valueFormatter: (value) => formatDateTime(value as string),
      },
      {
        field: "created_by",
        headerName: "Created by",
        width: 130,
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
            actions={[
              ...(resendable(row, now)
                ? [
                    {
                      label: resending === row.id ? "Resending…" : "Resend invite",
                      icon: <SendOutlined fontSize="small" />,
                      disabledReason: resending !== null ? "Another invite is being resent." : null,
                      onClick: () => void resend(row),
                    },
                  ]
                : []),
              ...(invitationStatus(row, now) === "Active"
                ? [
                    {
                      label: kindOf(row) === "link" ? "Revoke link" : "Revoke invite",
                      icon: <LinkOffOutlined fontSize="small" />,
                      destructive: true,
                      onClick: () => setRevoking(row),
                    },
                  ]
                : []),
            ]}
            tabIndex={tabIndex}
          />
        ),
      },
    ],
    // `resend` is remade each render; what it reads is listed here.
    [names, now, resending, tenantId, refetch],
  );

  const revoke = async (invitation: Invitation) => {
    await revokeInvitation(tenantId, invitation.id);
    await refetch();
  };

  /** A fresh invite to the same address and role, and the old one revoked if
   * it still worked, so only the newest link lets them in. Made first: if
   * making it fails, the old invite is left as it was. */
  async function resend(invitation: Invitation) {
    if (invitation.email === null) return;
    setResending(invitation.id);
    setResendError(null);
    try {
      const created = await createInvitation(tenantId, {
        role: invitation.role,
        email: invitation.email,
        ...EMAIL_INVITE,
      });
      if (invitationStatus(invitation, Date.now()) === "Active") {
        try {
          await revokeInvitation(tenantId, invitation.id);
        } catch (err) {
          setResendError(
            `The new invite was made, but the old one could not be revoked: ${
              err instanceof Error ? err.message : "unknown error"
            }`,
          );
        }
      }
      setResent(created);
      await refetch();
    } catch (err) {
      setResendError(err instanceof Error ? err.message : "Could not resend the invite");
    } finally {
      setResending(null);
    }
  }

  return (
    <Stack spacing={1.5}>
      <Stack direction="row" sx={{ alignItems: "flex-end", justifyContent: "space-between" }}>
        <Stack spacing={0.5}>
          <Typography variant="h6">Invitations</Typography>
          <Typography variant="body2" color="text.secondary">
            Live invites and links, plus email invites that expired in the last 30 days.
          </Typography>
        </Stack>
        <FormControlLabel
          control={<Switch checked={showEnded} onChange={(e) => setShowEnded(e.target.checked)} />}
          label="Show ended"
          sx={{ mr: 0, flexShrink: 0, whiteSpace: "nowrap" }}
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
      {resendError && <Alert severity="error">{resendError}</Alert>}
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
      {resent !== null && <ResentDialog created={resent} onClose={() => setResent(null)} />}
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

/** What became of a resent invite: e-mailed, or a link to pass on by hand
 * (no mail here, or the e-mail failed), shown now as it can't be later. */
function ResentDialog({ created, onClose }: { created: CreatedInvitation; onClose: () => void }) {
  const sent = created.email_delivery === "sent";
  const link = inviteUrl(window.location.origin, created.token);
  return (
    <Dialog open onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Invite resent</DialogTitle>
      <DialogContent>
        <Stack spacing={1.5} sx={{ pt: 1 }}>
          {sent ? (
            <Alert severity="success">A new invite was emailed to {created.email}.</Alert>
          ) : (
            <>
              <CopyableLink label={created.email ?? "Invite link"} link={link} copyIcon={false} />
              <Typography variant="body2" color="text.secondary">
                {linkSummary(created)}
              </Typography>
              <Typography
                variant="body2"
                color={created.email_delivery === "failed" ? "error" : "text.secondary"}
              >
                {created.email_delivery === "failed"
                  ? "The email couldn't be sent. Send them this link yourself."
                  : "Email isn't set up on this server, so nothing was sent. Send them this link yourself."}
              </Typography>
              <ShownOnceNote />
            </>
          )}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {sent ? (
          <Button onClick={onClose} variant="contained">
            Done
          </Button>
        ) : (
          <>
            <Button onClick={onClose} variant="outlined">
              Done
            </Button>
            <CopyLinkButton link={link} />
          </>
        )}
      </DialogActions>
    </Dialog>
  );
}
