import { Copy, Send, Unlink } from "lucide-react";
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
import type {
  OrganizationInvitation,
  OrganizationRole,
} from "@switch-console/switch-client/contracts/workspace";
import { needsOrganizationSignIn } from "@switch-console/switch-client/contracts/account";
import { organizationSignInUrl, organizationToSignInTo } from "../../../data/signIn";
import { workspaceClient } from "../../../data/clients";
import { formatDate, formatDateTime } from "../../../theme/format";
import { RECENTLY_EXPIRED_MS } from "../../workspace/InviteLinksSection";
import { signInThenMake, takeKeptChange } from "../afterSignIn";
import { DIRECTORY_ROLE_LABELS } from "./directoryRoles";

/** An invitation change kept across the admin's sign-in to the organization,
 * made once on coming back to this page (`afterSignIn.ts`): the addresses
 * still to invite, from the invite dialog, or a resend or revoke from here. */
export type InvitationChange =
  | { invite: { emails: string[]; role: OrganizationRole } }
  | { resend: { id: string; email: string } }
  | { revoke: { id: string; email: string } };
export const PENDING_INVITATION_KEY = "switch.pendingOrganizationInvitation";

/** The addresses of a kept invite, including one kept by a page from before
 * several could be sent at once. */
function keptEmails(invite: { emails?: string[]; email?: string }): string[] {
  return invite.emails ?? (invite.email !== undefined ? [invite.email] : []);
}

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
 * `version` changes, after invitations are sent. A change that needs the
 * admin's sign-in to the organization sends them to sign in and is made on
 * coming back, as invitations kept by the invite dialog are. */
export default function OrganizationInvitations({
  version,
  organizationId,
  selfId,
}: {
  version: number;
  organizationId: string;
  selfId: string;
}) {
  const [invitations, setInvitations] = useState<OrganizationInvitation[] | null>(null);
  const [loadError, setLoadError] = useState<Failure | null>(null);
  // Not useLoad: reading the invitations can ask for the admin's sign-in to
  // the organization, and the Sign in button needs it from the error itself.
  // Only the latest read is kept: two in flight can answer out of order.
  const latest = useRef(0);
  const reload = useCallback(async () => {
    const mine = ++latest.current;
    try {
      const read = await workspaceClient.organizationInvitations();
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

  // Once only: a change made again after the sign-in that still asks for one
  // is shown as the failure it is, not sent round again.
  const signInFor = useCallback(
    (change: InvitationChange, err: unknown, replayed: boolean): boolean => {
      if (replayed || !needsOrganizationSignIn(err)) return false;
      signInThenMake(PENDING_INVITATION_KEY, change, organizationId, selfId, organizationToSignInTo(err));
      return true;
    },
    [organizationId, selfId],
  );

  const invite = useCallback(
    async (emails: string[], role: OrganizationRole, replayed = false) => {
      setError(null);
      setNotice(null);
      const done: string[] = [];
      for (const [index, email] of emails.entries()) {
        try {
          await workspaceClient.inviteToOrganization(email, role);
          done.push(email);
        } catch (err) {
          if (signInFor({ invite: { emails: emails.slice(index), role } }, err, replayed)) return;
          setError(failure(err));
          break;
        }
      }
      if (done.length > 0) setNotice(`Invitation sent to ${done.join(", ")}.`);
      await reload();
    },
    [reload, signInFor],
  );

  const resend = useCallback(
    async ({ id, email }: { id: string; email: string }, replayed = false) => {
      setBusy(id);
      setError(null);
      setNotice(null);
      try {
        await workspaceClient.resendOrganizationInvitation(id);
        setNotice(`Invitation sent to ${email} again.`);
        await reload();
      } catch (err) {
        if (!signInFor({ resend: { id, email } }, err, replayed)) setError(failure(err));
      } finally {
        setBusy(null);
      }
    },
    [reload, signInFor],
  );

  /** The link the invitation's email carries, for the admin to send
   * themselves when the email is slow or lands in spam. */
  const copyLink = useCallback(async (invitation: OrganizationInvitation) => {
    if (!invitation.accept_url) return;
    setError(null);
    setNotice(null);
    try {
      await navigator.clipboard.writeText(invitation.accept_url);
      setNotice(`Invite link for ${invitation.email} copied.`);
    } catch {
      setError({ message: "Couldn't copy the link. Try again." });
    }
  }, []);

  /** Resend from the list: the account settings resend only a pending
   * invitation; a lapsed one is invited again, to the same address and role. */
  const resendRow = useCallback(
    async (invitation: OrganizationInvitation) => {
      if (directoryInvitationStatus(invitation, Date.now()) === "Active") {
        await resend({ id: invitation.id, email: invitation.email });
        return;
      }
      setBusy(invitation.id);
      try {
        await invite([invitation.email], invitation.role);
      } finally {
        setBusy(null);
      }
    },
    [resend, invite],
  );

  // Rejects on a refusal, so the confirmation shows it and stays open. A
  // sign-in the organization asks for sends the admin there instead, and the
  // revoke is made on coming back.
  const revoke = useCallback(
    async ({ id, email }: { id: string; email: string }, replayed = false) => {
      setError(null);
      setNotice(null);
      try {
        await workspaceClient.revokeOrganizationInvitation(id);
      } catch (err) {
        if (signInFor({ revoke: { id, email } }, err, replayed)) return;
        throw err;
      }
      setNotice(`Invitation to ${email} revoked.`);
      await reload();
    },
    [reload, signInFor],
  );

  // A change kept across the sign-in, made once on coming back.
  const replayedKept = useRef(false);
  useEffect(() => {
    if (replayedKept.current) return;
    replayedKept.current = true;
    const kept = takeKeptChange<InvitationChange>(PENDING_INVITATION_KEY, organizationId, selfId);
    if (kept === null) return;
    if ("resend" in kept) void resend(kept.resend, true);
    else if ("revoke" in kept)
      revoke(kept.revoke, true).catch((err: unknown) => setError(failure(err)));
    else void invite(keptEmails(kept.invite), kept.invite.role, true);
  }, [organizationId, selfId, resend, revoke, invite]);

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
                        onClick: () => void resendRow(row),
                      },
                    ]
                  : []),
                ...(status === "Active" && row.accept_url
                  ? [
                      {
                        label: "Copy invite link",
                        icon: <Copy size={18} />,
                        onClick: () => void copyLink(row),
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
    [now, busy, resendRow, copyLink],
  );

  const shown = error ?? loadError;

  return (
    <Stack spacing={1.5}>
      <Stack direction="row" sx={{ alignItems: "flex-end", justifyContent: "space-between" }}>
        <Stack spacing={0.5}>
          <Typography variant="h6">Invitations</Typography>
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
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
        loadError === null && <CircularProgress aria-label="Reading the invitations" />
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
          onConfirm={() => revoke({ id: revoking.id, email: revoking.email })}
          onClose={() => setRevoking(null)}
        />
      )}
    </Stack>
  );
}
