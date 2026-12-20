import { invitationSummary } from "@switch-console/chat-ui/model/workspace-offers";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { useCallback, useEffect, useState } from "react";
import { type AddressedInvitation, emailUnverified } from "@switch-console/switch-client/contracts/account";
import { accountClient } from "../../data/clients";
import { failureReason } from "../../telemetry/failure";
import { reportDone, reportFailed } from "../../telemetry/onboarding";
import ConfirmEmailNotice from "./ConfirmEmailNotice";

const fetchMyInvitations = (...args: Parameters<typeof accountClient.myInvitations>) => accountClient.myInvitations(...args);

// `unconfirmed`: refused because the account hasn't confirmed its address.
type Answer<T> = { rows: T[]; error: string | null; unconfirmed: boolean; loading: boolean };

function useAnswer<T>(load: () => Promise<T[]>, failed: string): Answer<T> & { retry: () => void } {
  const [answer, setAnswer] = useState<Answer<T>>({
    rows: [],
    error: null,
    unconfirmed: false,
    loading: true,
  });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let live = true;
    setAnswer((was) => ({ ...was, error: null, unconfirmed: false, loading: true }));
    load().then(
      (rows) => {
        if (live) setAnswer({ rows, error: null, unconfirmed: false, loading: false });
      },
      (err: unknown) => {
        if (live) {
          setAnswer({
            rows: [],
            error: err instanceof Error ? err.message : failed,
            unconfirmed: emailUnverified(err),
            loading: false,
          });
        }
      },
    );
    return () => {
      live = false;
    };
  }, [load, failed, attempt]);
  return { ...answer, retry: () => setAttempt((n) => n + 1) };
}

/** Invitations addressed to the signed-in person. */
export function useWorkspaceOffers() {
  const invitations = useAnswer(fetchMyInvitations, "Could not check for invitations to your address.");
  return { invitations, count: invitations.rows.length };
}

const ROW =
  "flex w-full items-center gap-3 rounded-md border border-border bg-background px-4 py-3 text-left transition-colors hover:bg-background-3 disabled:cursor-not-allowed disabled:opacity-50";

/** The invitations to accept, each switching into its workspace and then
 * going to `landing`. */
export function WorkspaceOfferRows({
  offers,
  landing,
  disabled,
  onBusy,
}: {
  offers: ReturnType<typeof useWorkspaceOffers>;
  landing: string;
  disabled: boolean;
  onBusy: (busy: boolean) => void;
}) {
  const [pending, setPending] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [unconfirmed, setUnconfirmed] = useState(false);

  const enter = useCallback(
    async (id: string, run: () => Promise<unknown>, failed: string) => {
      setPending(id);
      setError(null);
      setUnconfirmed(false);
      onBusy(true);
      try {
        await run();
        reportDone("invitation_accepted");
        window.location.assign(landing);
      } catch (err) {
        reportFailed("invitation_accepted", failureReason(err, { forbidden: "invite_invalid" }));
        setError(err instanceof Error ? err.message : failed);
        setUnconfirmed(emailUnverified(err));
        setPending(null);
        onBusy(false);
      }
    },
    [landing, onBusy],
  );

  const { invitations } = offers;
  const busy = disabled || pending !== null;
  return (
    <div className="space-y-2">
      {invitations.rows.map((invitation: AddressedInvitation) => (
        <button
          key={invitation.id}
          type="button"
          className={ROW}
          disabled={busy}
          onClick={() =>
            void enter(
              invitation.id,
              () => accountClient.acceptMyInvitation(invitation),
              `Could not join ${invitation.tenant_name}.`,
            )
          }
        >
          <span className="min-w-0 flex-1">
            <span className="block truncate font-medium text-foreground">{invitation.tenant_name}</span>
            <span className="block truncate text-xs text-muted-foreground">
              {invitationSummary(invitation.invited_by, invitation.role)}
            </span>
          </span>
          {pending === invitation.id ? <Spinner className="size-4" /> : <span className="text-sm">Accept</span>}
        </button>
      ))}
      {invitations.loading && (
        <p className="flex items-center gap-2 text-xs text-muted-foreground">
          <Spinner className="size-3" />
          Checking for invitations to your address…
        </p>
      )}
      {invitations.error !== null && invitations.unconfirmed && (
        <ConfirmEmailNotice message={invitations.error} />
      )}
      {invitations.error !== null && !invitations.unconfirmed && (
        <Alert variant="destructive" className="flex items-center gap-3">
          <span className="min-w-0 flex-1">{invitations.error}</span>
          <Button variant="outline" size="sm" onClick={invitations.retry}>
            Retry
          </Button>
        </Alert>
      )}
      {error && unconfirmed && <ConfirmEmailNotice message={error} />}
      {error && !unconfirmed && <Alert variant="destructive">{error}</Alert>}
    </div>
  );
}
