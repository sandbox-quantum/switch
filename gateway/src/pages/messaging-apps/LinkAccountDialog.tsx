import { CircleCheck, X } from "lucide-react";
import {
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import { useCallback, useEffect, useRef, useState } from "react";
import { SCREEN_READER_ONLY } from "../../components/screenReaderOnly";
import type { BridgeDetail, LinkCode } from "../../data/api";
import { platformLabel } from "../../theme/format";
import AccountSearch from "./AccountSearch";
import BuddyInAppButton, { useBuddyInApp } from "./BuddyInAppButton";
import { accountHandle, type LinkTarget } from "./chatAccounts";
import LinkConfirmation from "./LinkConfirmation";
import { rememberLinkStart } from "./linkReturn";

/** What the dialog is for: finding your account, or confirming a link that
 * waits on a code. */
export type LinkDialogOpen =
  | { app: BridgeDetail; confirm: null }
  | { app: BridgeDetail; confirm: LinkTarget }
  /** Opened on a link already made, coming back from the app it was made in. */
  | { app: BridgeDetail; confirm: null; linked: LinkOutcome };

/** A link that counts, made in the dialog: what it says once the account has
 * confirmed, and what the page says once the dialog has gone. */
export interface LinkOutcome {
  app: BridgeDetail;
  handle: string;
  /** The account's id on the platform. */
  externalUserId: string;
  /** A new link, or an older one now confirmed. */
  kind: "linked" | "confirmed";
}

/**
 * Link the signed-in person to their own account in a messaging app, on the
 * web, with the same confirmation Switch Console runs: say which account is
 * you, then confirm from it, by tapping the number Switch messages it or by
 * posting a one-time code.
 *
 * Opened on a link already waiting (Finish linking, Confirm), it goes straight
 * to confirming, and cancelling there closes it. Opened to link, cancelling
 * goes back to the search, since the likeliest reason is having picked the
 * wrong account.
 *
 * Closing is not cancelling: a waiting link stays, and its row offers a new
 * code for it.
 *
 * Once the link counts the dialog stays open and says so, until it is closed:
 * the person confirmed from the messaging app, and on coming back needs to
 * see that it worked rather than find the dialog gone.
 */
export default function LinkAccountDialog({
  open,
  currentUserId,
  onLinked,
  onClose,
}: {
  open: LinkDialogOpen | null;
  currentUserId: string | null;
  /** The moment the link counts, while the dialog stays up saying so: for
   *  the list behind it to show the account linked. */
  onLinked: (outcome: LinkOutcome) => void;
  /** Called whenever the dialog closes, with the link it made if it made
   *  one; the caller re-reads the accounts either way. */
  onClose: (outcome: LinkOutcome | null) => void;
}) {
  // Requests in flight, counted rather than flagged: a request from a screen
  // already left behind must not clear the hold for one still running.
  // Closing mid-request would abandon a claim or a code half-way, so the
  // flow's buttons are disabled meanwhile and this holds Escape and the
  // backdrop too.
  const [inFlight, setInFlight] = useState(0);
  const onBusy = useCallback((busy: boolean) => setInFlight((n) => n + (busy ? 1 : -1)), []);
  const busy = inFlight > 0;
  // Kept through the closing transition, so the dialog fades out with its
  // contents rather than as an empty box.
  const last = useRef(open);
  if (open !== null) last.current = open;
  const showing = last.current;

  return (
    <Dialog
      open={open !== null}
      onClose={() => {
        if (!busy) onClose(null);
      }}
      maxWidth="sm"
      fullWidth
      slotProps={{ paper: { sx: { borderRadius: "16px" } } }}
    >
      {/* Remounted per opening, so a new app or target starts clean. */}
      {showing !== null && (
        <LinkAccountFlow
          key={`${showing.app.bridge_id}:${showing.confirm?.identityId ?? ""}`}
          open={showing}
          currentUserId={currentUserId}
          busy={busy}
          onBusy={onBusy}
          onLinked={onLinked}
          onClose={onClose}
        />
      )}
    </Dialog>
  );
}

function LinkAccountFlow({
  open,
  currentUserId,
  busy,
  onBusy,
  onLinked,
  onClose,
}: {
  open: LinkDialogOpen;
  currentUserId: string | null;
  busy: boolean;
  onBusy: (busy: boolean) => void;
  onLinked: (outcome: LinkOutcome) => void;
  onClose: (outcome: LinkOutcome | null) => void;
}) {
  const [confirming, setConfirming] = useState(open.confirm !== null);
  const [linked, setLinked] = useState<LinkOutcome | null>("linked" in open ? open.linked : null);
  const platform = platformLabel(open.app.bridge_type);
  const title =
    linked !== null
      ? `Your ${platform} account is linked`
      : confirming
        ? `Confirm your ${platform} account`
        : `Link your ${platform} account`;

  return (
    <>
      <DialogTitle sx={{ fontSize: "1.0625rem", fontWeight: 600, pt: 3, pr: 8 }}>{title}</DialogTitle>
      <IconButton
        aria-label="Close"
        onClick={() => onClose(linked)}
        disabled={busy}
        sx={{ position: "absolute", top: 16, right: 16, width: 36, height: 36 }}
      >
        <X size={18} />
      </IconButton>
      <DialogContent sx={{ pb: 3 }}>
        <LinkAccountPanel
          open={open}
          currentUserId={currentUserId}
          doneLabel="Done"
          offerBuddy
          onBusy={onBusy}
          onConfirming={setConfirming}
          onLinked={(outcome) => {
            setLinked(outcome);
            onLinked(outcome);
          }}
          onDone={onClose}
        />
      </DialogContent>
      {/* Once linked, the panel's own Done is the way out. */}
      {linked === null && (
        <DialogActions sx={{ px: 3, py: 2, borderTop: "1px solid var(--sw-border)" }}>
          <Button variant="outlined" onClick={() => onClose(null)} disabled={busy}>
            Close
          </Button>
        </DialogActions>
      )}
    </>
  );
}

/**
 * Finding your account and confirming it, without a frame of its own: the
 * dialog above draws one, and so does a dialog that walks on to further steps
 * once the account is linked.
 *
 * A link that counts is said, with a `doneLabel` button, until that is
 * pressed: `onLinked` hears it the moment it counts, `onDone` when the
 * button is pressed, and `onDone` hears null when a confirmation the panel
 * was opened on is cancelled. With `offerBuddy`, where the person's
 * switch-buddy can go to that app, chatting with it there is offered in
 * place of the button, and the frame's own close is the way out.
 */
export function LinkAccountPanel({
  open,
  currentUserId,
  doneLabel,
  offerBuddy,
  onBusy,
  onConfirming,
  onLinked,
  onDone,
}: {
  open: LinkDialogOpen;
  currentUserId: string | null;
  doneLabel: string;
  offerBuddy: boolean;
  onBusy: (busy: boolean) => void;
  /** Whether the panel is confirming an account rather than finding one. */
  onConfirming: (confirming: boolean) => void;
  onLinked: (outcome: LinkOutcome) => void;
  onDone: (outcome: LinkOutcome | null) => void;
}) {
  const { app } = open;
  const [linked, setLinkedState] = useState<LinkOutcome | null>("linked" in open ? open.linked : null);
  // Where linking started, for the app's link back once it is confirmed there.
  const reopened = "linked" in open;
  useEffect(() => {
    if (reopened) return;
    const { pathname, search, hash } = window.location;
    rememberLinkStart(app.bridge_id, `${pathname}${search}${hash}`);
  }, [app.bridge_id, reopened]);
  const setLinked = (outcome: LinkOutcome) => {
    setLinkedState(outcome);
    onLinked(outcome);
  };
  const [waiting, setWaitingState] = useState<{ target: LinkTarget; code: LinkCode | null } | null>(
    open.confirm === null ? null : { target: open.confirm, code: null },
  );
  const setWaiting = (next: { target: LinkTarget; code: LinkCode | null } | null) => {
    setWaitingState(next);
    onConfirming(next !== null);
  };
  // One live region for the whole panel, there from its start, whose words
  // the screens change: a region inserted with its text is often not read
  // out, and the confirmation replaces the search in place.
  const [announcement, setAnnouncement] = useState("");

  return (
    <>
      <Box role="status" aria-live="polite" sx={SCREEN_READER_ONLY}>
        {announcement}
      </Box>
      {linked !== null ? (
        <LinkSucceeded
          outcome={linked}
          doneLabel={doneLabel}
          offerBuddy={offerBuddy}
          onAnnounce={setAnnouncement}
          onDone={() => onDone(linked)}
        />
      ) : waiting === null ? (
        <AccountSearch
          app={app}
          currentUserId={currentUserId}
          onBusy={onBusy}
          onAnnounce={setAnnouncement}
          onLinked={(username, externalUserId) =>
            setLinked({ app, handle: accountHandle(username), externalUserId, kind: "linked" })
          }
          onConfirm={(target, code) => setWaiting({ target, code })}
        />
      ) : (
        <LinkConfirmation
          key={waiting.target.identityId}
          app={app}
          target={waiting.target}
          initialCode={waiting.code}
          onBusy={onBusy}
          onAnnounce={setAnnouncement}
          onConfirmed={(identity) =>
            setLinked({
              app,
              handle: accountHandle(waiting.target.username),
              externalUserId: identity.external_user_id,
              kind: waiting.target.kind === "pending" ? "linked" : "confirmed",
            })
          }
          onCancelled={() => (open.confirm === null ? setWaiting(null) : onDone(null))}
          onStartAgain={() => setWaiting(null)}
        />
      )}
    </>
  );
}

/** What the panel says once the link counts, kept up until its button is
 * pressed. Takes focus, so a keyboard and a screen reader land on it. */
function LinkSucceeded({
  outcome,
  doneLabel,
  offerBuddy,
  onAnnounce,
  onDone,
}: {
  outcome: LinkOutcome;
  doneLabel: string;
  offerBuddy: boolean;
  onAnnounce: (text: string) => void;
  onDone: () => void;
}) {
  const text =
    outcome.kind === "linked"
      ? `Linked ${outcome.handle} to your Switch account.`
      : `${outcome.handle} is confirmed as yours.`;
  const detail = `Your agents now recognise you when you write from ${outcome.handle} in ${outcome.app.display_name}.`;
  useEffect(() => {
    onAnnounce(text);
  }, [text, onAnnounce]);
  const buddy = useBuddyInApp(outcome.app, outcome.externalUserId);
  const buddyOffered = offerBuddy && buddy !== null;
  const lead = useRef<HTMLElement | null>(null);
  useEffect(() => {
    lead.current?.focus();
  }, []);
  return (
    <Stack
      spacing={2}
      data-testid="link-succeeded"
      sx={{
        alignItems: "center",
        py: 2,
        textAlign: "center"
      }}>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          width: 56,
          height: 56,
          borderRadius: "50%",
          bgcolor: "var(--sw-success-muted)",
          color: "var(--sw-success-text)",
        }}
      >
        <CircleCheck size={32} aria-hidden />
      </Box>
      <Typography ref={lead} tabIndex={-1} variant="body1" sx={{ outline: "none", fontWeight: 600 }}>
        {text}
      </Typography>
      <Typography variant="body2" sx={{
        color: "text.secondary"
      }}>
        {detail}
      </Typography>
      {/* The buddy is the way on where it can go to the app; the dialog's corner still closes it. */}
      {buddyOffered ? (
        <BuddyInAppButton app={outcome.app} agentId={buddy.agentId} externalUserId={outcome.externalUserId} />
      ) : (
        <Button variant="contained" onClick={onDone}>
          {doneLabel}
        </Button>
      )}
    </Stack>
  );
}
