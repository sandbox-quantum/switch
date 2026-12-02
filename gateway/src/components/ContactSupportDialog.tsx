import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Link,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ExternalLink } from "lucide-react";
import { useEffect, useId, useState } from "react";
import { ApiError, sendSupportRequest } from "../data/api";
import { useAuth } from "../data/AuthContext";

/** Where to write when the dialog can't send: the server's default
 * `GATEWAY_SUPPORT_EMAIL`. */
export const SUPPORT_EMAIL = "support@switchagents.ai";
export const DOCS_URL =
  "https://docs.switchagents.ai/switch-rooms/getting-started";

/** Mirror the server's limits (`gateway/support.py`), so the form says so
 * before the server has to. */
const SUBJECT_MAX = 200;
const MESSAGE_MAX = 10_000;

type Phase =
  | { kind: "editing"; error: string | null; cannotSend: boolean }
  | { kind: "sending" }
  | { kind: "sent"; to: string };

const EDITING: Phase = { kind: "editing", error: null, cannotSend: false };

/** A link that opens the person's own mail app with what they wrote, for
 * when the server cannot send it. */
export function mailtoLink(subject: string, message: string): string {
  const params = new URLSearchParams({ subject, body: message });
  // URLSearchParams writes spaces as "+", which mail apps show literally.
  return `mailto:${SUPPORT_EMAIL}?${params.toString().replace(/\+/g, "%20")}`;
}

/**
 * The top bar's "?" on Switch Cloud: what someone writes here is e-mailed to
 * Switch support, replying to their account's address, with their workspace
 * and the page they are on. The server limits how often; when it says no,
 * its reason is shown as it gave it.
 */
export default function ContactSupportDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const titleId = useId();
  const { user, session } = useAuth();
  const [subject, setSubject] = useState("");
  const [message, setMessage] = useState("");
  const [phase, setPhase] = useState<Phase>(EDITING);

  // Each opening starts afresh once the last message was sent; an unsent
  // draft is kept, so closing by accident loses nothing.
  useEffect(() => {
    if (!open) return;
    setPhase((current) => {
      if (current.kind !== "sent") return current;
      setSubject("");
      setMessage("");
      return EDITING;
    });
  }, [open]);

  const busy = phase.kind === "sending";
  const ready = subject.trim() !== "" && message.trim() !== "" && !busy;
  const workspace = session?.tenant?.name ?? null;

  async function send() {
    setPhase({ kind: "sending" });
    try {
      const sent = await sendSupportRequest({
        subject: subject.trim(),
        message: message.trim(),
        // The path alone: a query or fragment may carry what is not ours to send.
        page: window.location.pathname,
      });
      setPhase({ kind: "sent", to: sent.sent_to });
    } catch (err) {
      const cannotSend =
        err instanceof ApiError && (err.status === 503 || err.status === 502);
      setPhase({
        kind: "editing",
        error:
          err instanceof Error ? err.message : "Your message couldn't be sent.",
        cannotSend,
      });
    }
  }

  return (
    <Dialog
      open={open}
      onClose={busy ? undefined : onClose}
      aria-labelledby={titleId}
      fullWidth
      maxWidth="sm"
    >
      <DialogTitle id={titleId}>Contact support</DialogTitle>
      {phase.kind === "sent" ? (
        <>
          <DialogContent>
            <Alert severity="success">
              Sent to {phase.to}. We'll reply to{" "}
              {user?.email ?? "your account's address"}.
            </Alert>
          </DialogContent>
          <DialogActions>
            <Button variant="contained" onClick={onClose}>
              Done
            </Button>
          </DialogActions>
        </>
      ) : (
        <>
          <DialogContent>
            <Stack spacing={2}>
              <Typography variant="body2" color="text.secondary">
                Tell us what's going on and the Switch team will reply by
                e-mail.
              </Typography>
              {phase.kind === "editing" && phase.error !== null && (
                <Alert severity="error">
                  {phase.error}
                  {phase.cannotSend && (
                    <>
                      {" "}
                      <Link href={mailtoLink(subject.trim(), message.trim())}>
                        Open in your e-mail app
                      </Link>
                    </>
                  )}
                </Alert>
              )}
              <TextField
                label="From"
                value={user ? `${user.name} <${user.email}>` : ""}
                disabled
                fullWidth
                size="small"
              />
              <TextField
                label="Subject"
                value={subject}
                onChange={(e) => setSubject(e.target.value)}
                disabled={busy}
                required
                fullWidth
                size="small"
                autoFocus
                slotProps={{ htmlInput: { maxLength: SUBJECT_MAX } }}
              />
              <TextField
                label="Message"
                value={message}
                onChange={(e) => setMessage(e.target.value)}
                disabled={busy}
                required
                fullWidth
                multiline
                minRows={5}
                maxRows={14}
                placeholder="What happened, what you expected, and any steps to reproduce it."
                slotProps={{ htmlInput: { maxLength: MESSAGE_MAX } }}
              />
              <Typography variant="caption" color="text.secondary">
                We'll include{" "}
                {workspace ? `your workspace (${workspace})` : "your workspace"}{" "}
                and the page you're on, to help us look into it.
              </Typography>
            </Stack>
          </DialogContent>
          <DialogActions sx={{ justifyContent: "space-between", px: 3, pb: 2 }}>
            <Link
              href={DOCS_URL}
              target="_blank"
              rel="noreferrer"
              variant="body2"
              sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
            >
              Browse the docs instead <ExternalLink size={14} />
            </Link>
            <Box sx={{ display: "flex", gap: 1 }}>
              <Button onClick={onClose} disabled={busy}>
                Cancel
              </Button>
              <Button
                variant="contained"
                onClick={() => void send()}
                disabled={!ready}
                startIcon={
                  busy ? (
                    <CircularProgress size={16} color="inherit" />
                  ) : undefined
                }
              >
                Send
              </Button>
            </Box>
          </DialogActions>
        </>
      )}
    </Dialog>
  );
}
