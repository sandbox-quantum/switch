import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { useState } from "react";
import {
  alreadySentText,
  type EmailConfirmationRequested,
  requestEmailConfirmation,
} from "../../data/api";

/** The server refused because the account hasn't confirmed its email address:
 * says so in the server's words, and offers to mail the link that confirms
 * it. */
export default function ConfirmEmailNotice({ message }: { message: string }) {
  const [sending, setSending] = useState(false);
  const [requested, setRequested] = useState<EmailConfirmationRequested | null>(null);
  const [error, setError] = useState<string | null>(null);

  const send = async () => {
    setSending(true);
    setError(null);
    try {
      setRequested(await requestEmailConfirmation());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not send the confirmation link.");
    } finally {
      setSending(false);
    }
  };

  return (
    <div className="flex flex-col gap-2" data-testid="confirm-email-notice">
      <Alert variant="warning">{message}</Alert>
      {requested !== null ? (
        <Alert variant="info">
          {requested.status === "already_sent"
            ? `${alreadySentText(requested)} Open it in this browser while signed in.`
            : `We sent a confirmation link to ${requested.email}. Open it in this browser while signed in.`}
        </Alert>
      ) : (
        <Button variant="outline" onClick={() => void send()} disabled={sending}>
          {sending && <Spinner size="sm" />}
          Send confirmation link
        </Button>
      )}
      {error !== null && <Alert variant="destructive">{error}</Alert>}
    </div>
  );
}
