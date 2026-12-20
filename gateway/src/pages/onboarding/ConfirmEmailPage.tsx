import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { useEffect, useState } from "react";
import type { EmailConfirmed } from "@switch-console/switch-client/contracts/account";
import { accountClient } from "../../data/clients";
import { useAuth } from "../../data/AuthContext";
import {
  clearPendingEmailConfirmation,
  storePendingInvite,
  takeInviteAfterConfirmation,
} from "../../data/sessionState";
import CenteredCard from "./CenteredCard";

/** A signed-in person arriving with the link that confirms their address.
 * The link is dropped from this tab whatever the answer: one that failed will
 * not succeed on a retry, and a new one is sent from where it was asked for. */
export default function ConfirmEmailPage({ token }: { token: string }) {
  const { refresh, session } = useAuth();
  const [confirmed, setConfirmed] = useState<EmailConfirmed | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The invitation that asked for this confirmation, from the tab it was
  // asked in, to go on to once confirmed.
  const [invite, setInvite] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    accountClient.confirmEmail(token).then(
      (answer) => {
        if (!current) return;
        if (session?.user) setInvite(takeInviteAfterConfirmation(session.user.id));
        setConfirmed(answer);
      },
      (err: unknown) => {
        if (current) setError(err instanceof Error ? err.message : "Could not confirm your address.");
      },
    );
    return () => {
      current = false;
    };
  }, [token]);

  const carryOn = async () => {
    clearPendingEmailConfirmation();
    if (invite !== null) storePendingInvite(invite);
    await refresh();
  };

  return (
    <CenteredCard title="Confirm your email address" subtitle="Confirming the address your account uses.">
      {error !== null ? (
        <div className="flex flex-col gap-3">
          <Alert variant="destructive">{error}</Alert>
          <Button variant="outline" onClick={() => void carryOn()}>
            Continue
          </Button>
        </div>
      ) : confirmed === null ? (
        <div className="flex items-center gap-2">
          <Spinner size="sm" />
          <span className="text-sm text-foreground-muted">Confirming…</span>
        </div>
      ) : (
        <div className="flex flex-col gap-3">
          <Alert variant="success">
            {confirmed.already_confirmed
              ? `${confirmed.email} was already confirmed.`
              : `${confirmed.email} is confirmed. You can now accept invitations sent to it.`}
          </Alert>
          <Button onClick={() => void carryOn()}>
            {invite !== null ? "Continue to your invitation" : "Continue"}
          </Button>
        </div>
      )}
    </CenteredCard>
  );
}
