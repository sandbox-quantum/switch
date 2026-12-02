import {
  Alert,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Stack,
  TextField,
} from "@mui/material";
import { useState } from "react";
import {
  type OrganizationInvitation,
  type OrganizationRole,
  inviteToOrganization,
  needsOrganizationSignIn,
  organizationToSignInTo,
} from "../../../data/api";
import { signInThenMake } from "../afterSignIn";
import { DIRECTORY_ROLE_LABELS } from "./directoryRoles";
import { type InvitationChange, PENDING_INVITATION_KEY } from "./OrganizationInvitations";

/** The same words as making someone Org Admin on the members page. */
export const ORG_ADMIN_BILLING_WARNING =
  "This person also becomes Org Admin in Switch Trust, with billing permissions.";

const ROLES: { value: OrganizationRole; help: string }[] = [
  { value: "member", help: "Joins the organization and its workspace." },
  { value: "org_admin", help: "Administers the organization and every workspace." },
];

/** Invite someone new to an organization whose members come from its account
 * settings: the invitation is made and e-mailed there, and accepting it signs
 * them in to the organization with the role picked here. What the account
 * settings refuse (a pending invitation, someone already in, a role above
 * yours) is shown in their words. Where the admin's sign-in to the
 * organization has to be done again, they are sent to do it, and the
 * invitation is sent on coming back (`OrganizationInvitations`). */
export default function InviteToOrganizationDialog({
  organizationName,
  organizationId,
  selfId,
  onInvited,
  onClose,
}: {
  organizationName: string;
  organizationId: string;
  selfId: string;
  onInvited: (invitation: OrganizationInvitation) => void;
  onClose: () => void;
}) {
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<OrganizationRole | "">("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    if (role === "") return;
    setSubmitting(true);
    setError(null);
    const invite = { email: email.trim(), role };
    try {
      onInvited(await inviteToOrganization(invite.email, invite.role));
    } catch (err) {
      if (needsOrganizationSignIn(err)) {
        const change: InvitationChange = { invite };
        signInThenMake(PENDING_INVITATION_KEY, change, organizationId, selfId, organizationToSignInTo(err));
        return;
      }
      setError(err instanceof Error ? err.message : "The invitation failed");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog open onClose={submitting ? undefined : onClose} fullWidth maxWidth="sm">
      <DialogTitle>Invite to {organizationName}</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          <TextField
            label="Email"
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            autoFocus
            required
            fullWidth
          />
          <TextField
            select
            label="Role"
            value={role}
            onChange={(e) => setRole(e.target.value as OrganizationRole)}
            helperText={ROLES.find((r) => r.value === role)?.help ?? " "}
            required
            fullWidth
          >
            {ROLES.map((r) => (
              <MenuItem key={r.value} value={r.value}>
                {DIRECTORY_ROLE_LABELS[r.value]}
              </MenuItem>
            ))}
          </TextField>
          {role === "org_admin" && <Alert severity="warning">{ORG_ADMIN_BILLING_WARNING}</Alert>}
          {error !== null && <Alert severity="error">{error}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={submitting}>
          Cancel
        </Button>
        <Button
          variant="contained"
          onClick={() => void submit()}
          disabled={submitting || role === "" || email.trim() === ""}
          startIcon={submitting ? <CircularProgress size={16} /> : undefined}
        >
          Send invitation
        </Button>
      </DialogActions>
    </Dialog>
  );
}
