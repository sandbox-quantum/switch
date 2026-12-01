import {
  Alert,
  Box,
  Button,
  Chip,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { useCallback, useEffect, useRef, useState } from "react";
import ConfirmDialog from "../../../components/ConfirmDialog";
import {
  type OrganizationInvitation,
  fetchOrganizationInvitations,
  needsOrganizationSignIn,
  organizationSignInUrl,
  organizationToSignInTo,
  resendOrganizationInvitation,
  revokeOrganizationInvitation,
} from "../../../data/api";
import { DIRECTORY_ROLE_LABELS } from "./directoryRoles";

/** The organization's pending invitations, as its account settings have
 * them, each to send again or revoke. Read again when `version` changes,
 * after an invitation is sent. */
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
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<Failure | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [revoking, setRevoking] = useState<OrganizationInvitation | null>(null);

  const resend = async (invitation: OrganizationInvitation) => {
    setBusy(invitation.id);
    setError(null);
    setNotice(null);
    try {
      await resendOrganizationInvitation(invitation.id);
      setNotice(`Invitation sent to ${invitation.email} again.`);
      await reload();
    } catch (err) {
      setError(failure(err));
    } finally {
      setBusy(null);
    }
  };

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

  const pending = (invitations ?? []).filter((invitation) => invitation.state === "pending");
  const shown = error ?? loadError;

  return (
    <Box>
      <Typography variant="h6" sx={{ mb: 1 }}>
        Pending invitations
      </Typography>
      <Stack spacing={1.5}>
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
        {invitations !== null && loadError === null && pending.length === 0 && (
          <Typography variant="body2" color="text.secondary">
            No invitations waiting to be accepted.
          </Typography>
        )}
        {pending.length > 0 && (
          <Table size="small" aria-label="Pending invitations">
            <TableHead>
              <TableRow>
                <TableCell>Email</TableCell>
                <TableCell>Role</TableCell>
                <TableCell>Expires</TableCell>
                <TableCell align="right" />
              </TableRow>
            </TableHead>
            <TableBody>
              {pending.map((invitation) => (
                <TableRow key={invitation.id} data-testid={`invitation-${invitation.id}`}>
                  <TableCell>{invitation.email}</TableCell>
                  <TableCell>
                    <Chip label={DIRECTORY_ROLE_LABELS[invitation.role]} size="small" variant="outlined" />
                  </TableCell>
                  <TableCell>{new Date(invitation.expires_at).toLocaleDateString()}</TableCell>
                  <TableCell align="right">
                    <Button
                      size="small"
                      disabled={busy !== null}
                      onClick={() => void resend(invitation)}
                    >
                      Resend
                    </Button>
                    <Button
                      size="small"
                      color="error"
                      disabled={busy !== null}
                      onClick={() => setRevoking(invitation)}
                    >
                      Revoke
                    </Button>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </Stack>
      {revoking !== null && (
        <ConfirmDialog
          open
          title="Revoke invitation"
          description={`${revoking.email} can no longer use this invitation to join.`}
          confirmLabel="Revoke"
          tone="destructive"
          onConfirm={() => revoke(revoking)}
          onClose={() => setRevoking(null)}
        />
      )}
    </Box>
  );
}

/** What went wrong, and, where the admin's sign-in to the organization's
 * account has to be done again, which organization to sign in to. */
type Failure = { message: string; signInTo?: string | null };

function failure(err: unknown): Failure {
  const message = err instanceof Error ? err.message : "The request failed";
  return needsOrganizationSignIn(err) ? { message, signInTo: organizationToSignInTo(err) } : { message };
}
