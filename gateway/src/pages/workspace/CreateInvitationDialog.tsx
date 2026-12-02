import ChevronLeft from "@mui/icons-material/ChevronLeft";
import CloseOutlined from "@mui/icons-material/CloseOutlined";
import ContentCopy from "@mui/icons-material/ContentCopy";
import LinkOutlined from "@mui/icons-material/LinkOutlined";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  InputAdornment,
  ListItemText,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useCallback, useState } from "react";
import {
  type CreateInvitationInput,
  type CreatedInvitation,
  type Invitation,
  type TenantRole,
  createInvitation,
  inviteToOrganizationWorkspace,
} from "../../data/api";
import { inviteUrl } from "../../data/sessionState";
import { announceInvitationCreated } from "./invitationEvents";
import { WORKSPACE_ROLES, workspaceRoleLabel } from "./roles";

/** Mirrors `MAX_INVITATION_USES` in the server's invitation schema. */
const MAX_INVITATION_USES = 100;

/** How long a link lasts, in hours: all within the server's limit of a year. */
export const EXPIRY_CHOICES: readonly { hours: number; label: string }[] = [
  { hours: 24, label: "1 day" },
  { hours: 24 * 7, label: "7 days" },
  { hours: 24 * 30, label: "30 days" },
  { hours: 24 * 90, label: "90 days" },
];
const DEFAULT_EXPIRY_HOURS = 24 * 7;
const DEFAULT_LINK_USES = "10";

/** An e-mail invite is for one person, once, for a week: nothing to choose. */
const EMAIL_INVITE = { expires_in_hours: DEFAULT_EXPIRY_HOURS, uses_remaining: 1 } as const;

// Loose on purpose: the server has the last word on what an address is.
const LOOKS_LIKE_EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/** The addresses in what was typed or pasted: separated by commas,
 * semicolons or white space. */
export function splitEmails(text: string): string[] {
  return text
    .split(/[\s,;]+/)
    .map((part) => part.trim())
    .filter((part) => part !== "");
}

function addEmails(current: string[], added: string[]): string[] {
  const seen = new Set(current.map((email) => email.toLowerCase()));
  const next = [...current];
  for (const email of added) {
    if (seen.has(email.toLowerCase())) continue;
    seen.add(email.toLowerCase());
    next.push(email);
  }
  return next;
}

/** What became of one address: invited (with the link, shown only now, and
 * what happened to the e-mail), or refused by the server. */
type EmailOutcome =
  | { email: string; created: CreatedInvitation; link: string }
  | { email: string; error: string };

type View =
  | { kind: "email" }
  | { kind: "link" }
  | { kind: "emailsDone"; outcomes: EmailOutcome[] }
  | { kind: "linkDone"; link: string; created: CreatedInvitation };

interface Props {
  open: boolean;
  tenantId: string;
  /** Made from the organization's settings, for any of its workspaces, rather
   * than from the workspace the session is in. */
  fromOrganization: boolean;
  workspaceName: string;
  emailEnabled: boolean;
  onClose: () => void;
}

/** Invites people by e-mail by default: one invite per address, each good
 * once, for a week, and only for someone signed in with that address. A
 * shareable link, for anyone who has it, is the other way in, with its own
 * expiry and number of uses. A token is returned once, at creation, so any
 * link the admin has to pass on is shown here and nowhere else. */
export default function CreateInvitationDialog({
  open,
  tenantId,
  fromOrganization,
  workspaceName,
  emailEnabled,
  onClose,
}: Props) {
  const [view, setView] = useState<View>({ kind: "email" });
  const [role, setRole] = useState<TenantRole>("member");
  const [emails, setEmails] = useState<string[]>([]);
  const [typing, setTyping] = useState("");
  const [hours, setHours] = useState(DEFAULT_EXPIRY_HOURS);
  const [uses, setUses] = useState(DEFAULT_LINK_USES);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleClose = useCallback(() => {
    setView({ kind: "email" });
    setRole("member");
    setEmails([]);
    setTyping("");
    setHours(DEFAULT_EXPIRY_HOURS);
    setUses(DEFAULT_LINK_USES);
    setError(null);
    onClose();
  }, [onClose]);

  const create = useCallback(
    (input: CreateInvitationInput) =>
      fromOrganization
        ? inviteToOrganizationWorkspace(tenantId, input)
        : createInvitation(tenantId, input),
    [tenantId, fromOrganization],
  );

  // Whatever is still in the box counts, so nobody has to press Enter first.
  const allEmails = addEmails(emails, splitEmails(typing));
  const invalid = allEmails.filter((email) => !LOOKS_LIKE_EMAIL.test(email));

  const sendInvites = useCallback(async () => {
    if (allEmails.length === 0 || invalid.length > 0) return;
    setSubmitting(true);
    setError(null);
    const outcomes: EmailOutcome[] = [];
    // One at a time: the server counts each against the workspace's daily
    // e-mail limit, and the order it answers in is the order shown.
    for (const email of allEmails) {
      try {
        const created = await create({ role, email, ...EMAIL_INVITE });
        outcomes.push({ email, created, link: inviteUrl(window.location.origin, created.token) });
      } catch (err) {
        outcomes.push({
          email,
          error: err instanceof Error ? err.message : "Could not create the invitation",
        });
      }
    }
    setSubmitting(false);
    if (outcomes.some((outcome) => "created" in outcome)) announceInvitationCreated();
    setView({ kind: "emailsDone", outcomes });
  }, [allEmails, invalid.length, create, role]);

  const createLink = useCallback(async () => {
    setSubmitting(true);
    setError(null);
    try {
      const created = await create({
        role,
        email: null,
        expires_in_hours: hours,
        uses_remaining: Number(uses),
      });
      setView({
        kind: "linkDone",
        link: inviteUrl(window.location.origin, created.token),
        created,
      });
      announceInvitationCreated();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not create the link");
    } finally {
      setSubmitting(false);
    }
  }, [create, role, hours, uses]);

  const usesValid =
    Number.isInteger(Number(uses)) && Number(uses) > 0 && Number(uses) <= MAX_INVITATION_USES;

  const roleField = (
    <TextField
      select
      label="Role"
      value={role}
      onChange={(e) => setRole(e.target.value as TenantRole)}
      slotProps={{ select: { renderValue: (value) => workspaceRoleLabel(value as TenantRole) } }}
    >
      {WORKSPACE_ROLES.map((option) => (
        <MenuItem key={option.role} value={option.role} sx={{ whiteSpace: "normal", maxWidth: 520 }}>
          <ListItemText
            primary={option.label}
            secondary={option.description}
            slotProps={{ secondary: { variant: "caption" } }}
          />
        </MenuItem>
      ))}
    </TextField>
  );

  const switchTo = (kind: "email" | "link") => {
    setError(null);
    setView({ kind });
  };

  return (
    // Held open while invites are being made: closed then, their links would
    // be created with nowhere to show them, and each is shown only once.
    <Dialog open={open} onClose={submitting ? undefined : handleClose} maxWidth="sm" fullWidth>
      <IconButton
        aria-label="Close"
        onClick={handleClose}
        disabled={submitting}
        sx={{ position: "absolute", top: 12, right: 16, width: 36, height: 36 }}
      >
        <CloseOutlined sx={{ fontSize: 18 }} />
      </IconButton>
      <DialogTitle sx={{ pr: 8 }}>Invite users to {workspaceName}</DialogTitle>
      <DialogContent>
        {view.kind === "email" && (
          <Stack spacing={2} sx={{ pt: 1 }}>
            {error && <Alert severity="error">{error}</Alert>}
            {!emailEnabled && (
              <Alert severity="info">
                Email isn't set up on this server, so nothing is sent: you'll get a link for each person to
                send them yourself.
              </Alert>
            )}
            <Autocomplete
              multiple
              freeSolo
              options={[]}
              value={emails}
              inputValue={typing}
              onInputChange={(_e, value, reason) => {
                // A separator typed, or a list pasted, turns into chips.
                if (reason === "input" && /[\s,;]/.test(value)) {
                  const parts = value.split(/[\s,;]+/);
                  const rest = /[\s,;]$/.test(value) ? "" : (parts.pop() ?? "");
                  setEmails((current) => addEmails(current, parts.filter((p) => p !== "")));
                  setTyping(rest);
                } else {
                  setTyping(value);
                }
              }}
              onChange={(_e, value) => setEmails(addEmails([], (value as string[]).flatMap(splitEmails)))}
              onBlur={() => {
                setEmails((current) => addEmails(current, splitEmails(typing)));
                setTyping("");
              }}
              renderValue={(value, getItemProps) =>
                value.map((email, index) => {
                  const { key, ...itemProps } = getItemProps({ index });
                  return (
                    <Chip
                      key={key}
                      label={email}
                      size="small"
                      color={LOOKS_LIKE_EMAIL.test(email) ? "default" : "error"}
                      {...itemProps}
                    />
                  );
                })
              }
              renderInput={(params) => (
                <TextField
                  {...params}
                  label="Emails"
                  placeholder={emails.length === 0 ? "name@company.com" : "Add another email…"}
                  error={invalid.length > 0}
                  helperText={
                    invalid.length > 0 ? `Not an email address: ${invalid.join(", ")}` : undefined
                  }
                />
              )}
            />
            {roleField}
          </Stack>
        )}

        {view.kind === "link" && (
          <Stack spacing={2} sx={{ pt: 1 }}>
            {error && <Alert severity="error">{error}</Alert>}
            {roleField}
            {/* Bottom-aligned: the uses box has no label of its own, it reads
                on from "Link expires after". */}
            <Stack direction="row" spacing={2} sx={{ alignItems: "flex-end" }}>
              <TextField
                select
                label="Link expires after"
                value={hours}
                onChange={(e) => setHours(Number(e.target.value))}
                fullWidth
              >
                {EXPIRY_CHOICES.map((choice) => (
                  <MenuItem key={choice.hours} value={choice.hours}>
                    {choice.label}
                  </MenuItem>
                ))}
              </TextField>
              <TextField
                type="number"
                value={uses}
                onChange={(e) => setUses(e.target.value)}
                error={!usesValid}
                helperText={usesValid ? undefined : `From 1 to ${MAX_INVITATION_USES}`}
                fullWidth
                slotProps={{
                  input: { endAdornment: <InputAdornment position="end">uses</InputAdornment> },
                  htmlInput: { min: 1, max: MAX_INVITATION_USES, "aria-label": "Uses" },
                }}
              />
            </Stack>
          </Stack>
        )}

        {view.kind === "linkDone" && (
          <Stack spacing={1.5} sx={{ pt: 1 }}>
            <CopyableLink label="Invite link" link={view.link} copyIcon={false} />
            <Typography variant="body2" color="text.secondary">
              {linkSummary(view.created)}
            </Typography>
            <ShownOnceNote />
          </Stack>
        )}

        {view.kind === "emailsDone" && <EmailOutcomes outcomes={view.outcomes} />}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {view.kind === "email" || view.kind === "link" ? (
          <>
            <Button
              onClick={() => switchTo(view.kind === "email" ? "link" : "email")}
              disabled={submitting}
              startIcon={view.kind === "email" ? <LinkOutlined /> : <ChevronLeft />}
              sx={{ mr: "auto" }}
            >
              {view.kind === "email" ? "Get a shareable link" : "Invite by email"}
            </Button>
            <Button onClick={handleClose} disabled={submitting}>
              Cancel
            </Button>
            <Button
              onClick={view.kind === "email" ? sendInvites : createLink}
              variant="contained"
              disabled={
                submitting ||
                (view.kind === "email" ? allEmails.length === 0 || invalid.length > 0 : !usesValid)
              }
              startIcon={submitting ? <CircularProgress size={16} /> : undefined}
            >
              {view.kind === "link"
                ? "Create link"
                : emailEnabled
                  ? allEmails.length > 1
                    ? "Send invites"
                    : "Send invite"
                  : allEmails.length > 1
                    ? "Create invites"
                    : "Create invite"}
            </Button>
          </>
        ) : view.kind === "linkDone" ? (
          <CopyThenDone text={view.link} onDone={handleClose} />
        ) : view.kind === "emailsDone" && toPassOn(view.outcomes).length > 0 ? (
          <CopyThenDone
            label={toPassOn(view.outcomes).length > 1 ? "Copy all" : "Copy link"}
            text={
              toPassOn(view.outcomes).length > 1
                ? emailLinkPairs(toPassOn(view.outcomes))
                : toPassOn(view.outcomes)[0].link
            }
            onDone={handleClose}
          />
        ) : (
          <Button onClick={handleClose} variant="contained">
            Done
          </Button>
        )}
      </DialogActions>
    </Dialog>
  );
}

const SHORT_DATE = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  year: "numeric",
});

/** What an invite grants, said under its link: "Joins as Member · Expires
 * 9 Dec 2026 · 10 uses". Uses only for a shareable link: an e-mail invite is
 * for one person. Said of several invites at once, "Join as". */
export function linkSummary(invitation: Invitation, several = false): string {
  const parts = [
    `${several ? "Join" : "Joins"} as ${workspaceRoleLabel(invitation.role)}`,
    `Expires ${SHORT_DATE.format(new Date(invitation.expires_at))}`,
  ];
  if (invitation.email === null)
    parts.push(invitation.uses_remaining === 1 ? "1 use" : `${invitation.uses_remaining} uses`);
  return parts.join(" · ");
}

/** The server keeps only a hash of a link, so it can't be shown again. */
export function ShownOnceNote({ several = false }: { several?: boolean }) {
  return (
    <Typography variant="body2" color="text.secondary">
      {several
        ? "Shown once. Copy them before you close this."
        : "Shown once. Copy it before you close this."}
    </Typography>
  );
}

/** The buttons once links are made: copying them is the main action until
 * it is done, then "Done" is. */
export function CopyThenDone({
  text,
  label = "Copy link",
  onDone,
}: {
  text: string;
  label?: string;
  onDone: () => void;
}) {
  const [copied, setCopied] = useState(false);
  return (
    <>
      <Button onClick={onDone} variant={copied ? "contained" : "outlined"}>
        Done
      </Button>
      <Button
        variant={copied ? "outlined" : "contained"}
        startIcon={<ContentCopy />}
        onClick={async () => {
          await navigator.clipboard.writeText(text);
          setCopied(true);
        }}
      >
        {copied ? "Copied" : label}
      </Button>
    </>
  );
}

/** Each address with its link, one pair a line, to paste into a message. */
export function emailLinkPairs(pairs: { email: string; link: string }[]): string {
  return pairs.map((pair) => `${pair.email} - ${pair.link}`).join("\n");
}

export function CopyableLink({
  label,
  link,
  copyIcon = true,
}: {
  label: string;
  link: string;
  /** Off where a "Copy link" button already copies this one link. */
  copyIcon?: boolean;
}) {
  const [copied, setCopied] = useState(false);
  return (
    <TextField
      value={link}
      label={label}
      fullWidth
      size="small"
      slotProps={{
        input: {
          readOnly: true,
          endAdornment: copyIcon && (
            <InputAdornment position="end">
              <Tooltip title={copied ? "Copied" : "Copy"}>
                <IconButton
                  onClick={async () => {
                    await navigator.clipboard.writeText(link);
                    setCopied(true);
                  }}
                  edge="end"
                  aria-label={`Copy ${label}`}
                >
                  <ContentCopy fontSize="small" />
                </IconButton>
              </Tooltip>
            </InputAdornment>
          ),
        },
      }}
    />
  );
}

type Made = Extract<EmailOutcome, { created: CreatedInvitation }>;

/** The invites made whose link the admin has to pass on: no mail here, or
 * the e-mail failed. */
function toPassOn(outcomes: EmailOutcome[]): Made[] {
  return outcomes.filter(
    (o): o is Made => "created" in o && o.created.email_delivery !== "sent",
  );
}

/** After sending: who was e-mailed, whose link the admin has to pass on, laid
 * out as a shareable link is, and what the server refused. */
function EmailOutcomes({ outcomes }: { outcomes: EmailOutcome[] }) {
  const sent = outcomes.filter(
    (o): o is Made => "created" in o && o.created.email_delivery === "sent",
  );
  const passOn = toPassOn(outcomes);
  const refused = outcomes.filter((o): o is Extract<EmailOutcome, { error: string }> => "error" in o);
  const failedToSend = passOn.some((o) => o.created.email_delivery === "failed");
  return (
    <Stack spacing={2} sx={{ pt: 1 }}>
      {sent.length > 0 && (
        <Alert severity="success">
          {sent.length === 1
            ? `Invite emailed to ${sent[0].email}.`
            : `Invites emailed to ${sent.length} people: ${sent.map((o) => o.email).join(", ")}.`}
        </Alert>
      )}
      {passOn.length > 0 && (
        <Stack spacing={1.5}>
          {passOn.map((o) => (
            <CopyableLink key={o.email} label={o.email} link={o.link} />
          ))}
          {/* Made together, so they share their role and expiry. */}
          <Typography variant="body2" color="text.secondary">
            {linkSummary(passOn[0].created, passOn.length > 1)}
          </Typography>
          <Typography variant="body2" color={failedToSend ? "error" : "text.secondary"}>
            {failedToSend
              ? passOn.length > 1
                ? "Some emails couldn't be sent. Send each person their link yourself; they're only shown here once."
                : "The email couldn't be sent. Send them their link yourself; it's only shown here once."
              : passOn.length > 1
                ? "Email isn't set up on this server, so nothing was sent. Send each person their link yourself; they're only shown here once."
                : "Email isn't set up on this server, so nothing was sent. Send them their link yourself; it's only shown here once."}
          </Typography>
        </Stack>
      )}
      {refused.length > 0 && (
        <Alert severity="error">
          <Box component="span" sx={{ display: "block", mb: 0.5 }}>
            {refused.length === 1 ? "This invite wasn't made:" : "These invites weren't made:"}
          </Box>
          {refused.map((o) => (
            <Box component="span" key={o.email} sx={{ display: "block" }}>
              {o.email}: {o.error}
            </Box>
          ))}
        </Alert>
      )}
    </Stack>
  );
}
