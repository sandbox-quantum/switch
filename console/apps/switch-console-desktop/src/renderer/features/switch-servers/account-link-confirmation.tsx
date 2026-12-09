import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { format } from 'date-fns';
import { Check, CircleCheck, Copy, ExternalLink } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import { BuddyInAppButton, useBuddyInApp } from '@renderer/features/switch-buddy/buddy-in-app';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useModalContext } from '@renderer/lib/modal/modal-provider';
import { openExternalUrl } from '@renderer/lib/open-external';
import { log } from '@renderer/utils/logger';
import type {
  LinkCode,
  LinkedIdentity,
  RemoteBridge,
} from '@shared/core/switch-servers/switch-servers';
import { accountHandle, commandToPost, linkRequestFailureText } from './link-accounts-prose';
import { useMyIdentities, useMyPendingIdentities } from './use-my-identities';

/** How often to look for the link having been confirmed. Nothing tells the app
 * when the code is posted, so it asks — for as long as the code is on screen,
 * expired or not: the expiry is read off this machine's clock, and one running
 * fast must not stop the app noticing a code that was posted in time. */
export const LINK_CONFIRMATION_POLL_MS = 3000;

/**
 * The link being confirmed.
 *
 * `pending` counts for nothing until the code is posted, and cancelling drops
 * it. `unverified` was made before links had to be confirmed and already
 * counts: cancelling withdraws only the code, and the link stays as it was.
 */
export type AccountLinkTarget = {
  /** The `ExternalUser` row id. */
  identityId: string;
  externalUsername: string;
  /** How to name the account when its username is a handle Switch made up
   * for someone the platform gave none (a Telegram account without a
   * username): their name as the platform shows it. Absent to name the
   * account by its handle. */
  displayName?: string;
  kind: 'pending' | 'unverified';
};

/**
 * Show the one-time code that confirms a link, and wait for it to be posted
 * from the account (CHOO-3881).
 *
 * The server keeps no copy of a code, so there is no "show it again": every
 * code shown after the first is a new one, and asking for it retires the last.
 *
 * A current server also messages the account with three numbers to pick from
 * (CHOO-4121). When that message went out, the number to tap leads, with a
 * button that opens the message where the platform can link to it, and the code
 * is the fallback; when it could not, the server says why and the code is all
 * there is.
 *
 * A pending link can also be cancelled somewhere else — by an admin, on another
 * device, by unlinking, by "Not me" or a wrong number in that message — and the
 * screen notices rather than waiting forever. An unverified link is watched in
 * the linked list instead, since the pending list leaves out requests for links
 * that already exist: "Not me" removes it, and its leaving the list is the sign.
 *
 * Once the link counts the screen says so and stays, until `doneLabel` is
 * pressed: the person confirmed it in the messaging app, and on coming back
 * needs to see that it worked rather than find the screen gone. Where the
 * person's switch-buddy can go to that app (`offerBuddyOn`), chatting with it
 * there takes the place of `doneLabel`, and the frame's own close is the way
 * out.
 */
export const AccountLinkConfirmation = observer(function AccountLinkConfirmation({
  workspaceId,
  bridgeId,
  bridgeDisplayName,
  target,
  initialCode,
  doneLabel,
  offerBuddyOn,
  onConfirmed,
  onDone,
  onCancelled,
  onStartAgain,
}: {
  workspaceId: string;
  bridgeId: string;
  bridgeDisplayName: string;
  target: AccountLinkTarget;
  /** The code a claim came back with. Null asks for a fresh one on open. */
  initialCode: LinkCode | null;
  /** The button that leaves the confirmed screen. */
  doneLabel: string;
  /** The app to offer chatting with switch-buddy on once linked, or null to
   * offer nothing (where the next step is that hand-off itself). */
  offerBuddyOn: RemoteBridge | null;
  /** The moment the link counts, while the screen stays up saying so. */
  onConfirmed: (identity: LinkedIdentity) => void;
  /** `doneLabel` pressed on the confirmed screen. */
  onDone: (identity: LinkedIdentity) => void;
  /** After the confirmation is withdrawn: a pending link is gone, an
   * unverified one stays as it was. Either way the code screen is done. */
  onCancelled: () => void;
  /** After a pending link was found cancelled somewhere else, to link again. */
  onStartAgain: () => void;
}) {
  const { setCloseGuard } = useModalContext();
  const [openedAt] = useState(() => Date.now());
  const [shown, setShown] = useState<ShownCode | null>(() =>
    initialCode === null ? null : arrived(initialCode)
  );
  const code = shown?.code ?? null;
  const [expiredCode, setExpiredCode] = useState<string | null>(null);
  const [issuing, setIssuing] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [gone, setGone] = useState(false);
  const expired = code !== null && expiredCode === code.code;

  const pollMs = gone ? false : LINK_CONFIRMATION_POLL_MS;
  const { identities, refresh } = useMyIdentities(workspaceId, pollMs);
  const { pending, updatedAt: pendingReadAt } = useMyPendingIdentities(
    target.kind === 'pending' ? workspaceId : null,
    pollMs
  );
  const confirmed = identities?.find((i) => i.id === target.identityId && i.verified) ?? null;
  const buddy = useBuddyInApp(workspaceId, offerBuddyOn);

  const issueCode = useCallback(async () => {
    setIssuing(true);
    setCloseGuard(true);
    setError(null);
    try {
      const result = await rpc.workspaces.issueIdentityLinkCode({
        workspaceId,
        bridgeId,
        identityId: target.identityId,
      });
      // Either way the lists may have moved: a new code changes when the
      // pending one expires, and a refusal may mean it was confirmed meanwhile.
      refresh();
      if (result.kind !== 'issued') {
        setError(linkRequestFailureText(result));
        return;
      }
      setShown(arrived(result.code));
      setCopied(false);
    } catch (cause) {
      setError(failureText(cause, 'Could not get a new code.'));
    } finally {
      setIssuing(false);
      setCloseGuard(false);
    }
  }, [workspaceId, bridgeId, target.identityId, refresh, setCloseGuard]);

  // Once per mount: a second request would retire the code the first one is
  // about to show.
  const askedOnOpen = useRef(false);
  useEffect(() => {
    if (initialCode !== null || askedOnOpen.current) return;
    askedOnOpen.current = true;
    void issueCode();
  }, [initialCode, issueCode]);

  useEffect(() => {
    if (shown === null || !Number.isFinite(shown.deadline)) return;
    const timer = setTimeout(
      () => setExpiredCode(shown.code.code),
      Math.max(0, shown.deadline - Date.now())
    );
    return () => clearTimeout(timer);
  }, [shown]);

  // Gone from the pending list and not linked either. Posting the code turns
  // the request into a link in one step, but the two lists are read separately,
  // so one read of each can straddle it and show neither. The pending read
  // counts only if it was made since the screen opened; then a read of the
  // linked accounts begun after it settles which happened.
  // An unverified link counts only as gone once this screen has seen it listed.
  const listed = identities?.some((i) => i.id === target.identityId) ?? false;
  const sawListed = useRef(false);
  useEffect(() => {
    if (listed) sawListed.current = true;
  }, [listed]);
  const absent =
    !gone &&
    confirmed === null &&
    identities !== null &&
    !listed &&
    (target.kind === 'pending'
      ? pending !== null &&
        pendingReadAt >= openedAt &&
        !pending.some((p) => p.id === target.identityId)
      : sawListed.current);
  useEffect(() => {
    if (!absent) return;
    let current = true;
    rpc.workspaces.listMyIdentities(workspaceId).then(
      (fresh) => {
        if (!current) return;
        if (fresh.some((i) => i.id === target.identityId)) refresh();
        else setGone(true);
      },
      (error: unknown) => log.warn('Could not check whether a link was cancelled', { error })
    );
    return () => {
      current = false;
    };
  }, [absent, workspaceId, target.identityId, refresh]);

  // Reported once, and only for a confirmation this screen saw happen: one
  // that was already confirmed when it opened is not a moment it witnessed.
  const sawUnconfirmed = useRef(false);
  const reportedConfirmation = useRef(false);
  useEffect(() => {
    if (identities === null) return;
    if (confirmed === null) {
      sawUnconfirmed.current = true;
      return;
    }
    if (!sawUnconfirmed.current || reportedConfirmation.current) return;
    reportedConfirmation.current = true;
    rpc.workspaces
      .reportIdentityConfirmed({
        workspaceId,
        bridgeId,
        identityId: target.identityId,
        kind: target.kind,
      })
      .catch((error: unknown) => log.warn('Could not report a confirmed link', { error }));
  }, [identities, confirmed, workspaceId, bridgeId, target.identityId, target.kind]);

  // Read through a ref so a caller's inline callback is not heard again on
  // every render.
  const onConfirmedRef = useRef(onConfirmed);
  useEffect(() => {
    onConfirmedRef.current = onConfirmed;
  });
  const reported = useRef(false);
  useEffect(() => {
    if (confirmed === null || reported.current) return;
    reported.current = true;
    onConfirmedRef.current(confirmed);
  }, [confirmed]);

  const cancel = async () => {
    setCancelling(true);
    setCloseGuard(true);
    setError(null);
    try {
      // Never the full unlink: that would also drop an unverified link, which
      // works today and is not what Cancel is about.
      const result = await rpc.workspaces.cancelIdentityLinkRequest({
        workspaceId,
        bridgeId,
        identityId: target.identityId,
      });
      refresh();
      if (result.kind !== 'cancelled') {
        setError(linkRequestFailureText(result));
        return;
      }
      onCancelled();
    } catch (cause) {
      setError(failureText(cause, 'Could not cancel.'));
    } finally {
      setCancelling(false);
      setCloseGuard(false);
    }
  };

  const copy = async () => {
    if (code === null) return;
    try {
      await navigator.clipboard.writeText(commandToPost(code));
      setCopied(true);
    } catch {
      setError('Could not copy the command. Select it and copy it by hand.');
    }
  };

  const handle = target.displayName ?? accountHandle(target.externalUsername);

  if (confirmed !== null) {
    return (
      <div
        className="flex w-full flex-col items-center gap-3 py-2 text-center"
        data-testid="account-link-confirmed"
      >
        <span className="flex size-12 items-center justify-center rounded-full bg-green-500/15 text-green-600 dark:text-green-500">
          <CircleCheck className="size-7" aria-hidden />
        </span>
        <p className="text-sm font-medium text-foreground">
          {target.kind === 'pending'
            ? `Linked ${handle} to your Switch account.`
            : `${handle} is confirmed as yours.`}
        </p>
        <p className="text-xs text-foreground-muted">
          Your agents now recognise you when you write from {handle} in {bridgeDisplayName}.
        </p>
        {buddy !== null && offerBuddyOn !== null ? (
          <BuddyInAppButton
            workspaceId={workspaceId}
            buddy={buddy}
            bridge={offerBuddyOn}
            externalUserId={confirmed.externalUserId}
          />
        ) : (
          <Button size="sm" autoFocus onClick={() => onDone(confirmed)}>
            {doneLabel}
          </Button>
        )}
      </div>
    );
  }

  // Only the latest message counts: a new code retires the buttons on the one
  // before.
  const prompt = code?.prompt ?? null;
  const promptSent = prompt?.sent === true;
  const promptLink = promptSent ? (prompt?.link ?? null) : null;

  if (gone) {
    return (
      <div
        className="flex w-full flex-col items-start gap-4"
        data-testid="account-link-confirmation"
      >
        <p className="text-sm text-foreground">
          {target.kind === 'unverified'
            ? `The link to ${handle} was removed — it may have been declined in ${bridgeDisplayName} — so it no longer works.`
            : promptSent
              ? `The link to ${handle} was cancelled — it may have been declined in ${bridgeDisplayName} — so its code no longer works.`
              : `The link to ${handle} was cancelled, so its code no longer works.`}
        </p>
        <Button size="sm" onClick={onStartAgain}>
          Start again
        </Button>
      </div>
    );
  }

  const busy = issuing || cancelling;
  const goal = target.kind === 'pending' ? 'finish linking' : 'confirm the link';
  const waiting = promptSent ? 'Waiting for confirmation.' : 'Waiting for the code.';

  const codeBox = (
    <div className={SHOWN_BOX}>
      {code === null ? (
        <span className="flex items-center gap-2 text-sm text-foreground-muted">
          <Spinner className="size-3.5" />
          Getting a code…
        </span>
      ) : (
        <span data-testid="link-code" className={`select-all ${shownText(expired)}`}>
          {code.code}
        </span>
      )}
      <Button
        variant="outline"
        size="sm"
        className="shrink-0"
        disabled={code === null || expired}
        onClick={() => void copy()}
      >
        {copied ? <Check className="size-3" /> : <Copy className="size-3" />}
        {copied ? 'Copied' : 'Copy'}
      </Button>
    </div>
  );

  const instructions = code !== null && (
    <p className="text-xs text-foreground-muted">
      <InlineCode text={code.instructions} />
    </p>
  );

  return (
    <div className="flex w-full flex-col gap-4" data-testid="account-link-confirmation">
      {prompt !== null && prompt.sent ? (
        <>
          <p className="text-sm text-foreground">
            {target.kind === 'pending'
              ? `We sent ${handle} a message in ${bridgeDisplayName}. Tap ${prompt.number} there to finish linking.`
              : `We sent ${handle} a message in ${bridgeDisplayName}. Tap ${prompt.number} there to confirm the link. The link keeps working meanwhile.`}
          </p>
          <div className={SHOWN_BOX}>
            <span data-testid="link-prompt-number" className={shownText(expired)}>
              {prompt.number}
            </span>
          </div>
          {promptLink !== null && (
            <Button
              size="sm"
              className="self-start"
              onClick={() =>
                void openExternalUrl(promptLink, `Could not open ${bridgeDisplayName}`)
              }
            >
              <ExternalLink className="size-3" />
              Open in {bridgeDisplayName}
            </Button>
          )}
          <div className="flex flex-col gap-2">
            <p className="text-xs text-foreground-muted">
              Didn’t get it, or tapping does nothing? Post this code from that account instead:
            </p>
            {codeBox}
            {instructions}
          </div>
        </>
      ) : (
        <>
          {prompt !== null && (
            <p data-testid="link-prompt-unavailable" className="text-xs text-foreground-muted">
              {prompt.unavailableReason === null
                ? `Couldn’t message ${handle} directly.`
                : `Couldn’t message ${handle} directly: ${prompt.unavailableReason}`}
            </p>
          )}
          <p className="text-sm text-foreground">
            {target.kind === 'pending'
              ? `To finish linking ${handle}, post this code from that account in ${bridgeDisplayName}.`
              : `Confirm ${handle} is yours by posting this code from that account in ${bridgeDisplayName}. The link keeps working meanwhile.`}
          </p>
          {codeBox}
          {instructions}
        </>
      )}

      {shown !== null &&
        (expired ? (
          <p className="text-xs text-amber-600 dark:text-amber-500">
            {promptSent
              ? `This code has expired. Send again to ${goal}.`
              : `This code has expired. Get a new one to ${goal}.`}
          </p>
        ) : (
          <p className="flex items-center gap-2 text-xs text-foreground-muted">
            <Spinner className="size-3" />
            {Number.isFinite(shown.deadline)
              ? `${waiting} ${promptSent ? 'The code' : 'It'} expires at ${format(shown.deadline, 'HH:mm')}.`
              : waiting}
          </p>
        ))}

      <div className="flex flex-wrap items-center gap-2">
        <Button
          variant={expired ? 'default' : 'outline'}
          size="sm"
          disabled={busy}
          onClick={() => void issueCode()}
        >
          {promptSent
            ? issuing
              ? 'Sending…'
              : 'Send again'
            : issuing
              ? 'Getting a code…'
              : 'Get a new code'}
        </Button>
        <Button variant="ghost" size="sm" disabled={busy} onClick={() => void cancel()}>
          {cancelling
            ? 'Cancelling…'
            : target.kind === 'pending'
              ? 'Cancel link'
              : 'Cancel confirmation'}
        </Button>
      </div>

      {error !== null && <p className="text-xs text-destructive">{error}</p>}
    </div>
  );
});

/** The box a code, or the number to tap, is shown in. */
const SHOWN_BOX =
  'flex items-center justify-between gap-3 rounded-md border border-border bg-background-1 px-3 py-2.5';

function shownText(expired: boolean): string {
  return `font-mono text-xl tracking-widest ${expired ? 'text-foreground-muted line-through' : 'text-foreground'}`;
}

/** A code with when it stops working, on this machine's clock. */
type ShownCode = { code: LinkCode; deadline: number };

/**
 * The deadline is counted from when the code arrived, by the lifetime the
 * server gave it, so a clock here that is minutes out still counts the right
 * minutes — and the time shown agrees with the clock the user is looking at.
 * The server's own `expiresAt` is used only when it sends no lifetime, and may
 * be NaN, which shows no expiry at all rather than a wrong one.
 */
function arrived(code: LinkCode): ShownCode {
  const deadline =
    code.expiresInSeconds !== null
      ? Date.now() + code.expiresInSeconds * 1000
      : Date.parse(code.expiresAt);
  return { code, deadline };
}

/** The server's instructions are a Markdown sentence whose only markup is
 * inline code — the command to post. Unbalanced backticks are shown as typed. */
function InlineCode({ text }: { text: string }) {
  const parts = text.split('`');
  if (parts.length % 2 === 0) return <>{text}</>;
  return (
    <>
      {parts.map((part, i) =>
        i % 2 === 1 ? (
          <code
            key={i}
            className="rounded bg-background-2 px-1 py-0.5 font-mono text-[11px] text-foreground"
          >
            {part}
          </code>
        ) : (
          <Fragment key={i}>{part}</Fragment>
        )
      )}
    </>
  );
}
