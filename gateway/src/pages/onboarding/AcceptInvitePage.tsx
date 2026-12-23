import { useEffect, useState } from "react";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { type InvitationPreview, emailUnverified } from "@switch-console/switch-client/contracts/account";
import { accountClient } from "../../data/clients";
import { useAuth } from "../../data/AuthContext";
import { clearPendingInvite } from "../../data/sessionState";
import { workspaceRoleLabel } from "../workspace/roles";
import CenteredCard from "./CenteredCard";
import ConfirmEmailNotice from "./ConfirmEmailNotice";
import { failureReason } from "../../telemetry/failure";
import { reportDone, reportFailed, useOnboardingPage } from "../../telemetry/onboarding";

/** "Join Acme in Acme Inc as Member": what the person is about to join,
 * before they accept. An organization invite link joins the organization,
 * so it names that alone: "Join Acme Inc as Member". */
export function joinSentence(preview: InvitationPreview): string {
  const role = workspaceRoleLabel(preview.role);
  if (preview.joins_organization && preview.organization_name !== null)
    return `Join ${preview.organization_name} as ${role}`;
  // An organization named as its workspace is said once.
  return preview.organization_name === null || preview.organization_name === preview.workspace_name
    ? `Join ${preview.workspace_name} as ${role}`
    : `Join ${preview.workspace_name} in ${preview.organization_name} as ${role}`;
}

/** A signed-in person arriving with an invite token. The server reads the
 * token and says what it is to before they accept, and refuses one that
 * would not work, so they never accept blind. */
export default function AcceptInvitePage({ token }: { token: string }) {
  const { refresh, session } = useAuth();
  const [preview, setPreview] = useState<InvitationPreview | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The invitation is to the account's address, which it hasn't confirmed.
  const [unconfirmed, setUnconfirmed] = useState(false);
  // Accepting an invitation to a workspace they're already in at its role or
  // above changes nothing; the session is in that workspace either way.
  const [alreadyIn, setAlreadyIn] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  useOnboardingPage("accept_invite");

  useEffect(() => {
    let current = true;
    accountClient.previewInvitation(token).then(
      (found) => {
        if (!current) return;
        reportDone("invite_opened");
        setPreview(found);
      },
      // Kept until they choose Continue, which drops it.
      (err: unknown) => {
        if (!current) return;
        reportFailed("invite_opened", failureReason(err, { forbidden: "invite_invalid" }));
        setUnconfirmed(emailUnverified(err));
        setError(err instanceof Error ? err.message : "Could not read the invitation");
      },
    );
    return () => {
      current = false;
    };
  }, [token]);

  // Accepting switches the session into the workspace, so success reloads
  // into it. Either way the token is spent from this tab: a failed one will
  // not succeed on a retry, and should not keep this screen in front of
  // everything else.
  const accept = async () => {
    setSubmitting(true);
    setError(null);
    try {
      const joined = await accountClient.acceptInvitation(token);
      reportDone("invitation_accepted");
      clearPendingInvite();
      if (joined.already_member) {
        setAlreadyIn(
          `You're already in ${joined.name} as ${workspaceRoleLabel(joined.role)}, so nothing changed.`,
        );
        setSubmitting(false);
        return;
      }
      window.location.assign("/");
    } catch (err) {
      reportFailed("invitation_accepted", failureReason(err, { forbidden: "invite_invalid" }));
      clearPendingInvite();
      setUnconfirmed(emailUnverified(err));
      setError(err instanceof Error ? err.message : "Could not accept the invitation");
      setSubmitting(false);
    }
  };

  const decline = async () => {
    if (preview !== null && error === null) reportDone("invitation_declined");
    clearPendingInvite();
    await refresh();
  };

  const subtitle =
    preview === null ? "You've been invited to a Switch workspace." : `${joinSentence(preview)}?`;

  return (
    <CenteredCard
      title={preview?.joins_organization ? "Join an organization" : "Join a workspace"}
      subtitle={subtitle}
    >
      {alreadyIn !== null ? (
        <div className="flex flex-col gap-3">
          <Alert variant="info">{alreadyIn}</Alert>
          <Button onClick={() => window.location.assign("/")}>Open the workspace</Button>
        </div>
      ) : error ? (
        <div className="flex flex-col gap-3">
          {unconfirmed ? (
            // Refused only for an invitation addressed to this account's own
            // address, so naming it says nothing new.
            <ConfirmEmailNotice
              message={
                session?.user
                  ? `To accept this invitation, confirm that ${session.user.email} is yours.`
                  : error
              }
              inviteToken={token}
            />
          ) : (
            <Alert variant="destructive">{error}</Alert>
          )}
          {/* The invitation stays good: following its link again comes back here. */}
          <Button variant="outline" onClick={decline}>
            {unconfirmed ? "Not now" : "Continue"}
          </Button>
        </div>
      ) : preview === null ? (
        <div className="flex items-center gap-2">
          <Spinner size="sm" />
          <span className="text-sm text-foreground-muted">Reading the invitation…</span>
        </div>
      ) : (
        <div className="flex gap-2">
          <Button
            className="flex-1"
            onClick={accept}
            disabled={submitting}
          >
            {submitting && <Spinner size="sm" />}
            Accept invitation
          </Button>
          <Button variant="outline" onClick={decline} disabled={submitting}>
            Decline
          </Button>
        </div>
      )}
    </CenteredCard>
  );
}
