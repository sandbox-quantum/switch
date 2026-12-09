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

/** Where to write when the dialog can't send, when the session does not say
 * (`support_email`, the server's `GATEWAY_SUPPORT_EMAIL`): its default. */
export const SUPPORT_EMAIL = "support@switchagents.ai";

/** Past about 2,000 characters some mail handlers (Windows' default among
 * them) cut a mailto link off or refuse it, so the fallback stays under. */
export const MAILTO_MAX = 1_800;
const SHORTENED =
  "\n\n[Shortened to fit. Please paste the rest of your message here.]";
export const DOCS_URL =
  "https://docs.switchagents.ai/switch-rooms/getting-started";

/** Mirror the server's limits (`gateway/support.py`), so the form says so
 * before the server has to. */
const SUBJECT_MAX = 200;
const MESSAGE_MAX = 10_000;

type Phase =
  | { kind: "editing"; error: string | null; cannotSend: boolean }
  | { kind: "sending" }
  | { kind: "sent" };

const EDITING: Phase = { kind: "editing", error: null, cannotSend: false };

function encodeMailto(to: string, subject: string, body: string): string {
  // Line breaks in a mailto body are CRLF (RFC 6068); URLSearchParams would
  // also write spaces as "+", which mail apps show literally.
  const params = new URLSearchParams({
    subject,
    body: body.replace(/\r?\n/g, "\r\n"),
  });
  return `mailto:${to}?${params.toString().replace(/\+/g, "%20")}`;
}

/** A link that opens the person's own mail app with what they wrote, for
 * when the server cannot send it, kept under `MAILTO_MAX`: a long message is
 * cut, with a note saying so, and `shortened` says it was. */
export function mailtoLink(
  to: string,
  subject: string,
  message: string,
): { href: string; shortened: boolean } {
  const whole = encodeMailto(to, subject, message);
  if (whole.length <= MAILTO_MAX) return { href: whole, shortened: false };
  // The longest start of the message that fits, with the note.
  let low = 0;
  let high = message.length;
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    if (
      encodeMailto(to, subject, message.slice(0, mid) + SHORTENED).length <=
      MAILTO_MAX
    ) {
      low = mid;
    } else {
      high = mid - 1;
    }
  }
  return {
    href: encodeMailto(to, subject, message.slice(0, low) + SHORTENED),
    shortened: true,
  };
}

function MailtoFallback({
  to,
  subject,
  message,
}: {
  to: string;
  subject: string;
  message: string;
}) {
  const { href, shortened } = mailtoLink(to, subject, message);
  return (
    <>
      {" "}
      <Link href={href}>Open in your e-mail app</Link>
      {shortened &&
        " (your message is long, so it opens with the start of it: paste the rest)"}
    </>
  );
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

  // Each opening starts afresh once the last message was sent. An unsent
  // draft is kept, so closing by accident loses nothing, but not the error
  // it was refused with: "try again in 12 minutes" is stale by then.
  useEffect(() => {
    if (!open) return;
    setPhase((current) => {
      if (current.kind === "sent") {
        setSubject("");
        setMessage("");
      }
      return current.kind === "sending" ? current : EDITING;
    });
  }, [open]);

  const busy = phase.kind === "sending";
  const ready = subject.trim() !== "" && message.trim() !== "" && !busy;
  const workspace = session?.tenant?.name ?? null;
  const supportEmail = session?.support_email ?? SUPPORT_EMAIL;

  async function send() {
    if (!ready) return;
    setPhase({ kind: "sending" });
    try {
      await sendSupportRequest({
        subject: subject.trim(),
        message: message.trim(),
        // The path alone: a query or fragment may carry what is not ours to send.
        page: window.location.pathname,
      });
      setPhase({ kind: "sent" });
    } catch (err) {
      // The server said it can't send (503) or couldn't (502), or it was
      // never reached at all (offline, timed out): the person's own mail app
      // is the way left. A refusal (429, 422) is for them to act on instead.
      const reached = err instanceof ApiError;
      setPhase({
        kind: "editing",
        error: reached
          ? err.message
          : `Your message couldn't be sent. Check you are online and try again, or write to ${supportEmail}.`,
        cannotSend: !reached || err.status === 503 || err.status === 502,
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
      slotProps={{
        paper: {
          component: "form",
          onSubmit: (event: React.FormEvent) => {
            event.preventDefault();
            void send();
          },
        },
      }}
    >
      <DialogTitle id={titleId}>Contact support</DialogTitle>
      {phase.kind === "sent" ? (
        <>
          <DialogContent>
            <Alert severity="success">
              Thank you for getting in touch. We'll look into this and get back
              to you.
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
              <Typography variant="body2" sx={{
                color: "text.secondary"
              }}>
                Tell us what's going on and the Switch team will reply by
                e-mail.
              </Typography>
              {phase.kind === "editing" && phase.error !== null && (
                <Alert severity="error">
                  {phase.error}
                  {phase.cannotSend && (
                    <MailtoFallback
                      to={supportEmail}
                      subject={subject.trim()}
                      message={message.trim()}
                    />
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
                onKeyDown={(event) => {
                  // Enter is a new line here; Ctrl or Cmd with it sends.
                  if (
                    event.key === "Enter" &&
                    (event.metaKey || event.ctrlKey)
                  ) {
                    event.preventDefault();
                    void send();
                  }
                }}
                slotProps={{ htmlInput: { maxLength: MESSAGE_MAX } }}
              />
              <Typography variant="caption" sx={{
                color: "text.secondary"
              }}>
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
              <Button type="button" onClick={onClose} disabled={busy}>
                Cancel
              </Button>
              <Button
                type="submit"
                variant="contained"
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
