import {
  Alert,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
} from "@mui/material";
import { useState } from "react";
import type { InstalledApp } from "@switch-console/switch-client/contracts/messaging";
import { messagingClient } from "../../data/clients";
import { platformLabel } from "../../theme/format";

/**
 * Disconnecting is the only way an install-created connection can be removed,
 * so this dialog carries the warning that would otherwise sit on the delete
 * (which is refused): the rooms survive and go internal-only, which is not
 * obvious and cannot be undone by re-installing.
 *
 * It can fail with the platform's own refusal, in which case nothing has been
 * destroyed and trying again is the right move — so the error is shown here
 * rather than closing the dialog on the way out. And it can succeed leaving
 * something the server can't remove (`left_behind`), which is said here
 * before the dialog closes, because nothing else says it.
 */

/**
 * What Disconnect does differs by platform, and telling an operator a
 * credential was revoked when it was not is the kind of thing that surfaces in
 * an incident review. Most platforms hold a token that Disconnect revokes and
 * so removes the app; the distributed Discord app holds none, so disconnecting
 * only stops Switch from using the bot — the bot stays in the server until it
 * is removed in Discord.
 *
 * Keyed on platform as a proxy for token-presence: the backend branches on
 * whether the install has a token, but that field is not surfaced here. Any
 * platform not listed gets the default (revoking) copy. `noun` is what the
 * platform calls the place installed into — a Discord "server", not a
 * "workspace". `rooms` is what happens to Switch's side: for most platforms
 * the whole connection goes, but a Telegram chat is one room on a connection
 * every other chat of the organisation keeps using.
 */
interface Copy {
  noun: string;
  effect: string;
  rooms: string;
}

const CONNECTION_ROOMS = (noun: string) =>
  "Rooms that used it are kept, but become internal-only: they " +
  `stop mirroring to the ${noun}, and installing again does not ` +
  "reattach them.";

const PLATFORM_COPY: Record<string, Copy> = {
  discord: {
    noun: "server",
    effect:
      "Switch will stop mirroring messages to and from it. The bot stays in " +
      "the Discord server until you remove it there — disconnecting here does " +
      "not remove it.",
    rooms: CONNECTION_ROOMS("server"),
  },
  telegram: {
    noun: "chat",
    effect: "The bot leaves the chat, and Switch stops mirroring it.",
    rooms:
      "The chat's room is kept, but becomes internal-only, and connecting " +
      "the chat again creates a new room rather than reattaching it. Other " +
      "connected Telegram chats are not affected, and Telegram stays on for " +
      "this organisation even when this is its last chat.",
  },
  // The distributed Teams app holds no per-workspace token to revoke: one
  // install serves the whole Microsoft organisation, so disconnecting only
  // stops Switch from using it, the same way Discord's bot stays in its
  // server until removed there.
  teams: {
    noun: "organisation",
    effect:
      "Switch stops listening there and is taken out of every team it was " +
      "in — rooms that used it become internal-only. This does not remove " +
      "the app itself: a Microsoft admin removes the Switch app in the " +
      "Teams admin center, and the enterprise application in the Microsoft " +
      "Entra admin center, to take it out of the organisation entirely.",
    rooms: CONNECTION_ROOMS("organisation"),
  },
  // Switch is a linked device of the team's phone, and cannot take itself off
  // the phone's list: disconnecting deletes its copy of the account, and the
  // admin removes the device on the phone.
  signal: {
    noun: "account",
    effect:
      "Switch deletes its copy of the account and stops mirroring its chats. " +
      "The phone still lists Switch as a linked device: remove ‘Switch’ " +
      "under Settings → Linked devices on the phone.",
    rooms:
      "Rooms that used it are kept, but become internal-only: they stop " +
      "mirroring to Signal, and linking the account again does not reattach " +
      "them.",
  },
};
const DEFAULT_COPY: Copy = {
  noun: "workspace",
  effect:
    "Switch's access token is revoked at the platform and the messaging app " +
    "it added is removed.",
  rooms: CONNECTION_ROOMS("workspace"),
};

/** What `platform` calls the place an install goes into: a Discord server,
 *  a Telegram chat, a Slack workspace. */
export function installNoun(platform: string): string {
  return (PLATFORM_COPY[platform] ?? DEFAULT_COPY).noun;
}

interface Props {
  install: InstalledApp | null;
  onClose: () => void;
  onDisconnected: () => void;
}

export default function DisconnectAppDialog({
  install,
  onClose,
  onDisconnected,
}: Props) {
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [leftBehind, setLeftBehind] = useState<string | null>(null);
  const copy = PLATFORM_COPY[install?.platform ?? ""] ?? DEFAULT_COPY;

  const finish = () => {
    setLeftBehind(null);
    onDisconnected();
  };

  const handleClose = () => {
    if (submitting) return;
    if (leftBehind !== null) {
      finish();
      return;
    }
    setError(null);
    onClose();
  };

  const handleDisconnect = async () => {
    if (!install) return;
    setSubmitting(true);
    setError(null);
    try {
      const ended = await messagingClient.disconnectApp(install.id);
      if (ended.left_behind) {
        setLeftBehind(ended.left_behind);
      } else {
        onDisconnected();
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to disconnect");
    } finally {
      setSubmitting(false);
    }
  };

  if (leftBehind !== null) {
    return (
      <Dialog open={!!install} onClose={handleClose} fullWidth maxWidth="xs">
        <DialogTitle>Disconnected</DialogTitle>
        <DialogContent>
          <Alert severity="warning">{leftBehind}</Alert>
        </DialogContent>
        <DialogActions>
          <Button variant="contained" onClick={finish}>
            Done
          </Button>
        </DialogActions>
      </Dialog>
    );
  }

  return (
    <Dialog open={!!install} onClose={handleClose} fullWidth maxWidth="xs">
      <DialogTitle>Disconnect the app</DialogTitle>
      <DialogContent>
        <DialogContentText>
          Disconnect Switch from the {platformLabel(install?.platform ?? "")}{" "}
          {copy.noun} <b>{install?.name ?? install?.external_workspace_id}</b>?{" "}
          {copy.effect}
        </DialogContentText>
        <DialogContentText sx={{ mt: 2 }}>{copy.rooms}</DialogContentText>
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={handleClose} disabled={submitting}>
          Cancel
        </Button>
        <Button
          color="error"
          variant="contained"
          onClick={handleDisconnect}
          disabled={submitting}
          startIcon={submitting ? <CircularProgress size={16} /> : undefined}
        >
          Disconnect
        </Button>
      </DialogActions>
    </Dialog>
  );
}
