import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type {
  EmailConfirmationRequested,
  JoinableWorkspaces,
  PendingInvitations,
} from '@shared/core/workspaces/invitations';

export function pendingInvitationsKey(serverId: string): readonly unknown[] {
  return ['pending-invitations', serverId];
}

/**
 * The invitations waiting for the signed-in account on a server.
 *
 * One query per server, shared by every view that asks, so the switcher's badge
 * and its rows cannot disagree about how many there are.
 */
export function usePendingInvitations(serverId: string): UseQueryResult<PendingInvitations> {
  return useQuery({
    queryKey: pendingInvitationsKey(serverId),
    queryFn: () => rpc.switchServers.listPendingInvitations(serverId),
    staleTime: 60_000,
  });
}

export function InvitedBadge() {
  return (
    <span className="shrink-0 rounded bg-[var(--sel-soft)] px-1 py-px text-[10px] font-medium tracking-wide text-foreground uppercase">
      Invited
    </span>
  );
}

export function joinableWorkspacesKey(serverId: string): readonly unknown[] {
  return ['joinable-workspaces', serverId];
}

/**
 * The workspaces open to the signed-in account's domain on a server, shared
 * the way {@link usePendingInvitations} is.
 */
export function useJoinableWorkspaces(serverId: string): UseQueryResult<JoinableWorkspaces> {
  return useQuery({
    queryKey: joinableWorkspacesKey(serverId),
    queryFn: () => rpc.switchServers.listJoinableWorkspaces(serverId),
    staleTime: 60_000,
  });
}

/**
 * The server's message when it won't list what the account's address opens
 * until the account confirms it, from either list: the same answer for both.
 */
export function emailUnverifiedMessage(
  ...answers: (PendingInvitations | JoinableWorkspaces | undefined)[]
): string | null {
  for (const answer of answers) {
    if (answer?.kind === 'email_unverified') return answer.message;
  }
  return null;
}

/**
 * "We sent a link to X; you can send another in N minutes", for a link that
 * went out moments ago.
 */
export function alreadySentText(requested: EmailConfirmationRequested): string {
  const minutes = Math.max(1, Math.ceil(requested.retryAfterSeconds / 60));
  return `We sent a link to ${requested.email}; you can send another in ${minutes} minute${minutes === 1 ? '' : 's'}.`;
}

/**
 * Says the account's address isn't confirmed, in the server's words, and mails
 * the link that confirms it. The link opens the server's dashboard in the
 * browser, where the person signs in to the same account. `compact` is for
 * narrow places such as the workspace switcher.
 */
export function ConfirmEmailNotice({
  serverId,
  message,
  compact,
}: {
  serverId: string;
  message: string;
  compact: boolean;
}) {
  const [sending, setSending] = useState(false);
  const [requested, setRequested] = useState<EmailConfirmationRequested | null>(null);
  const [error, setError] = useState<string | null>(null);

  const send = async () => {
    setSending(true);
    setError(null);
    try {
      setRequested(await rpc.switchServers.requestEmailConfirmation(serverId));
    } catch (cause) {
      setError(failureText(cause, 'Could not send the confirmation link.'));
    } finally {
      setSending(false);
    }
  };

  const text = compact ? 'text-xs' : 'text-sm';
  return (
    <div
      className={compact ? 'flex flex-col gap-1.5' : 'flex flex-col gap-2'}
      data-testid="confirm-email-notice"
    >
      <p className={`${text} text-foreground`}>{message}</p>
      {requested !== null ? (
        <p className={`${text} text-foreground-muted`} data-testid="confirm-email-sent">
          {requested.status === 'already_sent'
            ? alreadySentText(requested)
            : `We sent a confirmation link to ${requested.email}.`}{' '}
          Open it in your browser, signed in to this account, then check again here.
        </p>
      ) : (
        <Button
          variant="outline"
          size="sm"
          className="self-start"
          onClick={() => void send()}
          disabled={sending}
        >
          {sending && <Spinner className="size-3" />}
          Send confirmation link
        </Button>
      )}
      {error !== null && <p className={`${text} text-destructive`}>{error}</p>}
    </div>
  );
}
