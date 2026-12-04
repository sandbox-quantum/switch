import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { useEffect, useState } from "react";
import {
  ApiError,
  alreadySentText,
  type EmailConfirmationRequested,
  fetchAuthConfig,
  fetchMe,
  requestEmailConfirmation,
} from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { keepInviteForConfirmation, readPendingInvite, storePendingInvite } from "../../data/sessionState";
import { oidcSignInButtons } from "@switch-console/chat-ui/model/sign-in-options";

/** The server refused because the account hasn't confirmed its email address:
 * says so (in `message`, the server's words or the screen's own), and offers
 * to mail the link that confirms it.
 *
 * `inviteToken`, from accepting an invitation, is kept for the tab the link
 * opens, which goes on to the invitation once the address is confirmed.
 *
 * An account with a password of its own, on a server that also signs people
 * in through an identity provider, may have meant to use that, which vouches
 * for the address: it is offered, keeping the invitation across the sign-out.
 * Anyone else gains nothing from it: a sign-in there that left the address
 * unconfirmed would only leave it so again. */
export default function ConfirmEmailNotice({
  message,
  inviteToken,
}: {
  message: string;
  inviteToken?: string;
}) {
  const { session, logout } = useAuth();
  const [sending, setSending] = useState(false);
  const [requested, setRequested] = useState<EmailConfirmationRequested | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The identity provider's name, where signing in there instead may help.
  const [provider, setProvider] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    Promise.all([fetchMe(), fetchAuthConfig()]).then(
      ([me, config]) => {
        if (!current || !me.has_password || !config.oidc_enabled) return;
        const [first] = oidcSignInButtons(config.oidc_login_options ?? [], config.oidc_provider_label ?? null);
        if (first !== undefined) setProvider(first.label);
      },
      // Without them, the hint is left out; nothing else depends on them.
      () => {},
    );
    return () => {
      current = false;
    };
  }, []);

  const send = async () => {
    setSending(true);
    setError(null);
    try {
      setRequested(await requestEmailConfirmation());
      if (inviteToken !== undefined) keepInviteForConfirmation(inviteToken);
    } catch (err) {
      // A mail relay that refused it: retrying may never help, so name where
      // to turn, where Switch Cloud says.
      if (err instanceof ApiError && err.status === 502 && session?.support_email)
        setError(
          `We couldn't send the email. Try again later, or contact ${session.support_email} if it keeps happening.`,
        );
      else setError(err instanceof Error ? err.message : "We couldn't send the email.");
    } finally {
      setSending(false);
    }
  };

  const signInThere = async () => {
    // Signing out drops a pending invitation; it is put back for the sign-in.
    const pending = readPendingInvite();
    await logout();
    if (pending !== null) storePendingInvite(pending);
  };

  return (
    <div className="flex flex-col gap-3" data-testid="confirm-email-notice">
      <p className="text-sm">{message}</p>
      {requested !== null ? (
        <Alert variant="info">
          {requested.status === "already_sent"
            ? `${alreadySentText(requested)} `
            : `Check ${requested.email} for an email from Switch Rooms. `}
          {inviteToken !== undefined
            ? "Open its link in a browser where you're signed in to this account, and it brings you back to this invitation."
            : "Open its link in a browser where you're signed in to this account."}
        </Alert>
      ) : (
        <Button onClick={() => void send()} disabled={sending}>
          {sending && <Spinner size="sm" />}
          Email me a confirmation link
        </Button>
      )}
      {error !== null && <Alert variant="destructive">{error}</Alert>}
      {provider !== null && (
        <p className="text-sm text-foreground-muted">
          {`Usually sign in with ${provider}? `}
          <button
            type="button"
            className="cursor-pointer text-indigo-600 underline-offset-2 hover:underline dark:text-indigo-300"
            onClick={() => void signInThere()}
          >
            {`Sign out and continue with ${provider}`}
          </button>
        </p>
      )}
    </div>
  );
}
