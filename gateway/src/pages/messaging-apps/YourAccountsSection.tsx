import { Clock, ExternalLink, Link } from "lucide-react";
import { Alert, Box, Button, Chip, CircularProgress, Divider, Stack, Typography } from "@mui/material";
import { webPageChannelLinks } from "@switch-console/chat-ui/model/channel-links";
import { Fragment, useEffect, useRef, useState } from "react";
import ConfirmDialog from "../../components/ConfirmDialog";
import BrandTile from "../../components/connectors/BrandTile";
import InfoTip from "../../components/InfoTip";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import { ApiError, type BridgeDetail, cancelLinkRequest, releaseBridgeIdentity } from "../../data/api";
import { linkTargetFor } from "../../data/channelLinks";
import { formatDate, platformLabel, sentenceCase } from "../../theme/format";
import {
  type AccountLine,
  accountHandle,
  accountsByApp,
  findableNote,
  statusColor,
  unavailableReason,
} from "./chatAccounts";
import LinkAccountDialog, { type LinkDialogOpen, type LinkOutcome } from "./LinkAccountDialog";
import { LINKED_PARAM, takeLinkStart, withLinkedMarker } from "./linkReturn";
import type { MyAccounts } from "./useMyAccounts";

/** Beside a link made before links had to be confirmed. */
const NOT_CONFIRMED_HELP =
  "This link was made before Switch asked accounts to confirm their links. It still works. Confirm it from the account: by tapping the number in a message from Switch, where Switch can send one, or by posting a one-time code.";

/** Beside a link waiting to be confirmed, which is not a link yet. */
const WAITING_HELP =
  "This account isn't linked until it confirms the link: by tapping the number in a message from Switch, where Switch can send one, or by posting a one-time code. Until then your agents don't recognise you here.";

/** An app just added and seen running, on which to open linking an account
 * once accounts asked for at `askedAt` or later have been read. */
export interface LinkOffer {
  app: BridgeDetail;
  askedAt: number;
}

/**
 * Who you are in each messaging app connected to the workspace: every role
 * sees this, since linking is something each person does for themselves.
 * Agents set to answer only their owner recognise someone only through an
 * account linked here.
 *
 * One block per app, listing each of your accounts in it with what can be
 * done to that account. A person may hold several accounts in one app, or a
 * link waiting next to one that counts, so an app is a list, never one slot.
 */
export default function YourAccountsSection({
  apps,
  appsFailed,
  accounts,
  logos,
  currentUserId,
  standsHere,
  showHeading,
  linkOffer,
  onLinkOfferSettled,
}: {
  /** The workspace's messaging apps, null until they have loaded. */
  apps: BridgeDetail[] | null;
  /** Loading them failed. */
  appsFailed: boolean;
  accounts: MyAccounts;
  logos: ReadonlyMap<string, string>;
  currentUserId: string | null;
  /** Whether the viewer belongs to the workspace. The platform operator can
   *  enter one they do not, and Switch links accounts only to its people. */
  standsHere: boolean;
  /** The heading tells this section apart from the admin's table; on a page
   *  holding only this list it is left out. */
  showHeading: boolean;
  /** Linking to open by itself, unless you already hold or await an account
   *  in that app; settled once opened or passed over. */
  linkOffer: LinkOffer | null;
  onLinkOfferSettled: () => void;
}) {
  const [dialog, setDialog] = useState<LinkDialogOpen | null>(null);
  const [toUnlink, setToUnlink] = useState<{ app: BridgeDetail; line: AccountLine; others: string[] } | null>(
    null,
  );
  const [cancelling, setCancelling] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  // The app whose block takes focus next: after an account's row is removed,
  // the button that opened the dialog is gone, and focus would fall to the
  // top of the page.
  const [focusApp, setFocusApp] = useState<string | null>(null);
  const { linked, pending, refresh } = accounts;

  // Back from a messaging app's link once it is confirmed there
  // (`?linked=<app>`): to where linking started, if elsewhere in this
  // browser; otherwise this page says so, from the person's own accounts.
  const [linkedIn, setLinkedIn] = useState(() =>
    new URLSearchParams(window.location.search).get(LINKED_PARAM),
  );
  useEffect(() => {
    if (linkedIn === null) return;
    const startedFrom = takeLinkStart(linkedIn);
    if (startedFrom !== null && !startedFrom.startsWith(window.location.pathname)) {
      window.location.replace(withLinkedMarker(startedFrom, linkedIn));
      return;
    }
    if (apps === null || linked === null) return;
    const app = apps.find((each) => each.bridge_id === linkedIn);
    const account = linked.find((each) => each.bridge_id === linkedIn);
    if (standsHere && app !== undefined && account !== undefined) {
      const outcome: LinkOutcome = {
        app,
        handle: accountHandle(account.external_username),
        externalUserId: account.external_user_id,
        kind: "linked",
      };
      setDialog((open) => open ?? { app, confirm: null, linked: outcome });
    }
    // Taken from the address, so a refresh or Back does not open it again.
    const url = new URL(window.location.href);
    url.searchParams.delete(LINKED_PARAM);
    window.history.replaceState(window.history.state, "", url);
    setLinkedIn(null);
  }, [linkedIn, apps, linked, standsHere]);

  useEffect(() => {
    if (linkOffer === null) return;
    if (!standsHere) {
      onLinkOfferSettled();
      return;
    }
    // Read before the app was added, the lists cannot speak for it.
    if (
      linked === null ||
      pending === null ||
      accounts.linkedAskedAt < linkOffer.askedAt ||
      accounts.pendingReadAt < linkOffer.askedAt
    ) {
      return;
    }
    const id = linkOffer.app.bridge_id;
    const holds = linked.some((i) => i.bridge_id === id) || pending.some((p) => p.bridge_id === id);
    if (!holds) setDialog((open) => open ?? { app: linkOffer.app, confirm: null });
    onLinkOfferSettled();
  }, [linkOffer, standsHere, linked, pending, accounts.linkedAskedAt, accounts.pendingReadAt, onLinkOfferSettled]);

  const cancel = async (app: BridgeDetail, line: AccountLine) => {
    setCancelling(line.id);
    setError(null);
    try {
      await cancelLinkRequest(app.bridge_id, line.id);
      setFocusApp(app.bridge_id);
    } catch (e) {
      // Nothing was waiting: confirmed from the account since this row was
      // read (a number tapped on a phone), or cancelled elsewhere. The re-read
      // below shows which, so it is not an error to report.
      if (!(e instanceof ApiError && e.status === 404)) {
        setError(e instanceof Error ? e.message : "Could not cancel the link.");
      }
    } finally {
      setCancelling(null);
      // Either way: a refusal means it was confirmed or cancelled meanwhile.
      refresh();
    }
  };

  const closeDialog = (outcome: LinkOutcome | null) => {
    if (dialog !== null) setFocusApp(dialog.app.bridge_id);
    setDialog(null);
    refresh();
    if (outcome !== null) {
      setNotice(
        outcome.kind === "linked"
          ? `Linked ${outcome.handle} in ${outcome.app.display_name}.`
          : `${outcome.handle} in ${outcome.app.display_name} is confirmed.`,
      );
    }
  };

  const heading = showHeading && (
    <Stack
      direction="row"
      spacing={1}
      sx={{
        alignItems: "center",
        mb: 2
      }}>
      <Typography variant="h6" component="h2">
        Your accounts
      </Typography>
      <InfoTip>Agents use these to tell it&apos;s you talking.</InfoTip>
    </Stack>
  );

  let body;
  if (!standsHere) {
    body = (
      <Typography variant="body2" sx={{
        color: "text.secondary"
      }}>
        You&apos;re here as the platform operator, not as a member of this workspace, so there are no accounts of
        yours to link here.
      </Typography>
    );
  } else if (apps === null || linked === null || pending === null) {
    body =
      appsFailed || accounts.error !== null ? (
        <Alert severity="error">Could not load your accounts. Reload the page to try again.</Alert>
      ) : (
        <CircularProgress size={24} aria-label="Loading your accounts" />
      );
  } else if (apps.length === 0) {
    body = (
      <Typography variant="body2" sx={{
        color: "text.secondary"
      }}>
        No messaging apps are connected to this workspace yet.
      </Typography>
    );
  } else {
    const groups = accountsByApp(apps, linked, pending);
    body = (
      <>
        {/* A re-read that failed after the lists loaded: what is shown may
            be out of date, and the page says so rather than looking fine. */}
        {accounts.error !== null && (
          <Alert severity="warning" sx={{ mb: 2, overflowWrap: "anywhere" }}>
            Couldn&apos;t refresh your accounts, so this may be out of date: {accounts.error}
          </Alert>
        )}
        <Box sx={{ border: "1px solid var(--sw-border)", borderRadius: "16px", px: 2 }}>
          {groups.map(({ app, accounts: lines }, i) => (
            <Fragment key={app.bridge_id}>
              {i > 0 && <Divider />}
              <AppAccounts
                app={app}
                lines={lines}
                logoUrl={logos.get(app.bridge_type) ?? null}
                cancelling={cancelling}
                takeFocus={focusApp === app.bridge_id}
                onFocusTaken={() => setFocusApp(null)}
                onLink={() => setDialog({ app, confirm: null })}
                onConfirm={(line) =>
                  setDialog({
                    app,
                    confirm: {
                      identityId: line.id,
                      username: line.username,
                      kind: line.kind === "pending" ? "pending" : "unverified",
                    },
                  })
                }
                onCancel={(line) => void cancel(app, line)}
                onUnlink={(line) =>
                  setToUnlink({
                    app,
                    line,
                    others: lines
                      .filter((other) => other.id !== line.id && other.kind !== "pending")
                      .map((other) => other.name),
                  })
                }
              />
            </Fragment>
          ))}
        </Box>
      </>
    );
  }

  return (
    <Box component="section" aria-label="Your accounts">
      {heading}
      {error !== null && (
        <Alert severity="error" sx={{ mb: 2 }} onClose={() => setError(null)}>
          {error}
        </Alert>
      )}
      {body}

      <LinkAccountDialog open={dialog} currentUserId={currentUserId} onLinked={refresh} onClose={closeDialog} />

      <ConfirmDialog
        open={toUnlink !== null}
        title="Unlink chat account"
        description={toUnlink && unlinkText(toUnlink.app, toUnlink.line, toUnlink.others)}
        confirmLabel="Unlink"
        tone="destructive"
        onConfirm={async () => {
          if (toUnlink === null) return;
          try {
            await releaseBridgeIdentity(toUnlink.app.bridge_id, toUnlink.line.id);
            setFocusApp(toUnlink.app.bridge_id);
            setNotice(`Unlinked ${toUnlink.line.name}.`);
          } finally {
            refresh();
          }
        }}
        onClose={() => setToUnlink(null)}
      />

      <SuccessSnackbar message={notice} onClose={() => setNotice(null)} />
    </Box>
  );
}

/** What unlinking costs, said for the case at hand: with another account
 * still linked in the same app, agents there go on recognising the person. */
function unlinkText(app: BridgeDetail, line: AccountLine, others: string[]): string {
  const handle = line.name;
  return others.length === 0
    ? `${handle} in ${app.display_name} will stop being recognised as you. Agents there will treat your messages as coming from an unknown person until you link it again.`
    : `${handle} in ${app.display_name} will stop being recognised as you. You stay linked there as ${others.join(", ")}.`;
}

function AppAccounts({
  app,
  lines,
  logoUrl,
  cancelling,
  takeFocus,
  onFocusTaken,
  onLink,
  onConfirm,
  onCancel,
  onUnlink,
}: {
  app: BridgeDetail;
  lines: AccountLine[];
  logoUrl: string | null;
  cancelling: string | null;
  takeFocus: boolean;
  onFocusTaken: () => void;
  onLink: () => void;
  onConfirm: (line: AccountLine) => void;
  onCancel: (line: AccountLine) => void;
  onUnlink: (line: AccountLine) => void;
}) {
  const platform = platformLabel(app.bridge_type);
  const homeLinks = app.home_url ? webPageChannelLinks(app.home_url) : null;
  const unavailable = unavailableReason(app);
  const findable = findableNote(app);
  const counting = lines.some((line) => line.kind !== "pending");
  // An app named after its platform reads as the platform alone: "Mattermost ·
  // Mattermost" says nothing twice.
  const title = app.display_name === platform ? platform : `${platform} · ${app.display_name}`;
  const linkButton = useRef<HTMLButtonElement>(null);
  const block = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!takeFocus) return;
    // The link button, unless it is disabled; then the block itself.
    (linkButton.current && !linkButton.current.disabled ? linkButton.current : block.current)?.focus();
    onFocusTaken();
  }, [takeFocus, onFocusTaken]);

  return (
    <Stack
      ref={block}
      tabIndex={-1}
      direction="row"
      spacing={2}
      aria-label={title}
      role="group"
      sx={{
        alignItems: "flex-start",
        py: 2,
        outline: "none"
      }}>
      <BrandTile slug={app.bridge_type} name={platform} size={36} logoUrl={logoUrl} />
      <Box sx={{ minWidth: 0, flexGrow: 1 }}>
        <Stack
          direction="row"
          spacing={1}
          sx={{
            alignItems: "center",
            minHeight: 36
          }}>
          <Typography variant="body2" noWrap sx={{ fontWeight: 500, flexGrow: 1, minWidth: 0 }}>
            {title}
          </Typography>
          {app.status !== "active" && (
            <Chip size="small" label={sentenceCase(app.status)} color={statusColor(app.status)} />
          )}
          {homeLinks && (
            <Button
              size="small"
              color="inherit"
              startIcon={<ExternalLink size={18} />}
              {...linkTargetFor(homeLinks.primary)}
              aria-label={`Open ${app.display_name}`}
            >
              Open
            </Button>
          )}
          {homeLinks?.browser && (
            <Button
              size="small"
              color="inherit"
              href={homeLinks.browser}
              target="_blank"
              rel="noreferrer noopener"
              aria-label={`Open ${app.display_name} in your browser`}
            >
              In browser
            </Button>
          )}
          <Button
            ref={linkButton}
            variant={lines.length === 0 ? "outlined" : "text"}
            size="small"
            startIcon={<Link size={18} />}
            disabled={unavailable !== null}
            aria-label={counting ? `Link another account in ${app.display_name}` : `Link account in ${app.display_name}`}
            onClick={onLink}
          >
            {counting ? "Link another account" : "Link account"}
          </Button>
        </Stack>

        {/* Said in the row, not in a tooltip on the greyed buttons, which a
            keyboard cannot reach. */}
        {unavailable !== null && (
          <Typography
            variant="body2"
            sx={{
              color: "text.secondary",
              mb: 0.5
            }}>
            {unavailable}
          </Typography>
        )}

        {lines.length === 0 ? (
          <Stack direction="row" spacing={0.5} sx={{
            alignItems: "center"
          }}>
            <Typography variant="body2" sx={{
              color: "text.secondary"
            }}>
              Not linked
            </Typography>
            {findable && <InfoTip label="How to become findable">{findable}</InfoTip>}
          </Stack>
        ) : (
          lines.map((line) => (
            <AccountRow
              key={`${line.kind}:${line.id}`}
              app={app}
              line={line}
              unavailable={unavailable !== null}
              cancelling={cancelling === line.id}
              onConfirm={() => onConfirm(line)}
              onCancel={() => onCancel(line)}
              onUnlink={() => onUnlink(line)}
            />
          ))
        )}
      </Box>
    </Stack>
  );
}

function AccountRow({
  app,
  line,
  unavailable,
  cancelling,
  onConfirm,
  onCancel,
  onUnlink,
}: {
  app: BridgeDetail;
  line: AccountLine;
  unavailable: boolean;
  cancelling: boolean;
  onConfirm: () => void;
  onCancel: () => void;
  onUnlink: () => void;
}) {
  const handle = line.name;
  // Every row's buttons say whose they are: "Unlink" ten times over tells a
  // screen reader nothing.
  const whose = `${handle} in ${app.display_name}`;
  return (
    <Stack
      direction="row"
      spacing={1}
      data-testid="account-line"
      sx={{
        alignItems: "center",
        py: 0.5
      }}>
      <Stack
        direction="row"
        spacing={0.75}
        sx={{
          alignItems: "center",
          minWidth: 0,
          flexGrow: 1
        }}>
        {line.kind === "pending" && <Clock size={14} style={{ color: "var(--mui-palette-text-secondary)" }} />}
        <Typography variant="body2" noWrap sx={{
          color: "text.secondary"
        }}>
          {line.kind === "pending"
            ? `${handle} · Waiting for confirmation${line.requestedBy ? ` · started by ${line.requestedBy}` : ""}`
            : `${handle} · linked ${formatDate(line.linkedAt)}`}
        </Typography>
        {line.kind === "unverified" && <Chip size="small" label="Not confirmed" />}
        {line.kind !== "linked" && (
          <InfoTip label={`About ${whose}`}>{line.kind === "pending" ? WAITING_HELP : NOT_CONFIRMED_HELP}</InfoTip>
        )}
      </Stack>
      {line.kind !== "linked" && (
        <Button
          size="small"
          variant="outlined"
          disabled={unavailable}
          aria-label={line.kind === "pending" ? `Finish linking ${whose}` : `Confirm ${whose}`}
          onClick={onConfirm}
        >
          {line.kind === "pending" ? "Finish linking" : "Confirm"}
        </Button>
      )}
      {line.kind === "pending" ? (
        <Button size="small" color="inherit" loading={cancelling} aria-label={`Cancel link to ${whose}`} onClick={onCancel}>
          Cancel link
        </Button>
      ) : (
        <Button size="small" variant="outlined" color="error" aria-label={`Unlink ${whose}`} onClick={onUnlink}>
          Unlink
        </Button>
      )}
    </Stack>
  );
}
