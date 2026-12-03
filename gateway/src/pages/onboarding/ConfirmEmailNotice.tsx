import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { useState } from "react";
import { requestEmailConfirmation } from "../../data/api";

/** The server refused because the account hasn't confirmed its email address:
 * says so in the server's words, and offers to mail the link that confirms
 * it. */
export default function ConfirmEmailNotice({ message }: { message: string }) {
  const [sending, setSending] = useState(false);
  const [sentTo, setSentTo] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const send = async () => {
    setSending(true);
    setError(null);
    try {
      const sent = await requestEmailConfirmation();
      setSentTo(sent.sent_to);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not send the confirmation link.");
    } finally {
      setSending(false);
    }
  };

  return (
    <div className="flex flex-col gap-2" data-testid="confirm-email-notice">
      <Alert variant="warning">{message}</Alert>
      {sentTo !== null ? (
        <Alert variant="info">
          We sent a confirmation link to {sentTo}. Open it in this browser while signed in.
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
