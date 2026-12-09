import { Copy, Link as LinkIcon, Mail, X } from "lucide-react";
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
  type OrganizationInviteLink,
  createOrganizationInviteLink,
  type OrganizationRole,
  inviteToOrganization,
  needsOrganizationSignIn,
  organizationToSignInTo,
  type TenantRole,
  createInvitation,
  inviteToOrganizationWorkspace,
} from "../../data/api";
import { inviteUrl } from "../../data/sessionState";
import { announceInvitationCreated } from "./invitationEvents";
import { signInThenMake } from "../organization/afterSignIn";
import { DIRECTORY_ROLE_LABELS } from "../organization/users/directoryRoles";
import {
  type InvitationChange,
  PENDING_INVITATION_KEY,
} from "../organization/users/OrganizationInvitations";
import { WORKSPACE_ROLES, workspaceRoleLabel } from "./roles";

/** Mirrors `MAX_INVITATION_USES` in the server's invitation schema. */
const MAX_INVITATION_USES = 100;
/** Mirrors `MAX_ORGANIZATION_LINK_USES` and `_HOURS`: a link to an
 * organization kept in its account settings is narrower. */
const MAX_ORGANIZATION_LINK_USES = 50;
const MAX_ORGANIZATION_LINK_HOURS = 24 * 30;

/** How long a link lasts, in hours: all within the server's limit of a year. */
export const EXPIRY_CHOICES: readonly { hours: number; label: string }[] = [
  { hours: 24, label: "1 day" },
  { hours: 24 * 7, label: "7 days" },
  { hours: 24 * 30, label: "30 days" },
  { hours: 24 * 90, label: "90 days" },
];
const ORGANIZATION_EXPIRY_CHOICES = EXPIRY_CHOICES.filter(
  (choice) => choice.hours <= MAX_ORGANIZATION_LINK_HOURS,
);
const DEFAULT_EXPIRY_HOURS = 24 * 7;
const DEFAULT_LINK_USES = "10";

/** An e-mail invite is for one person, once, for a week: nothing to choose. */
const EMAIL_INVITE = { expires_in_hours: DEFAULT_EXPIRY_HOURS, uses_remaining: 1 } as const;

// Loose on purpose: the server has the last word on what an address is.
const LOOKS_LIKE_EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
// The same for an email domain, typed with or without its "@".
const LOOKS_LIKE_DOMAIN = /^@?[a-z0-9-]+(\.[a-z0-9-]+)+$/i;

/** What an organization invite link grants, said under it: "Joins as
 * Member · Expires 9 Dec 2026 · 10 uses · Only for acme.com". */
export function organizationLinkSummary(link: OrganizationInviteLink): string {
  const parts = [
    "Joins as Member",
    `Expires ${SHORT_DATE.format(new Date(link.expires_at))}`,
    link.uses_remaining === 1 ? "1 use" : `${link.uses_remaining} uses`,
  ];
  if (link.allowed_domains?.length) parts.push(`Only for ${link.allowed_domains.join(", ")}`);
  return parts.join(" · ");
}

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
 * what happened to the e-mail), invited through the organization's account
 * settings (which e-mail it themselves, and give the e-mail's link where
 * they can, to send it yourself too), or refused. A refusal that asks for
 * the admin's sign-in to the organization says which one. */
type EmailOutcome =
  | { email: string; created: CreatedInvitation; link: string }
  | { email: string; sentByDirectory: true; link: string | null }
  | { email: string; error: string };

/** The roles of an organization whose members come from its account settings
 * (WorkOS), as Switch Trust names them. */
const DIRECTORY_ROLES: { role: OrganizationRole; description: string }[] = [
  { role: "member", description: "Joins the organization and its workspace." },
  { role: "org_admin", description: "Administers the organization and every workspace." },
];

/** The same words as making someone Org Admin on the members page. */
export const ORG_ADMIN_BILLING_WARNING =
  "This person also becomes Org Admin in Switch Trust, with billing permissions.";

type View =
  | { kind: "email" }
  | { kind: "link" }
  | { kind: "emailsDone"; outcomes: EmailOutcome[] }
  | { kind: "linkDone"; link: string; summary: string };

interface Props {
  open: boolean;
  tenantId: string;
  /** Made from the organization's settings, for any of its workspaces, rather
   * than from the workspace the session is in. */
  fromOrganization: boolean;
  workspaceName: string;
  emailEnabled: boolean;
  /** Invite to the organization through its account settings (WorkOS)
   * rather than to a workspace: Member or Admin, e-mailed by them, and no
   * shareable link, as an invitation there is for one address; each address's
   * own link is shown once sent, to pass on too. `tenantId`
   * and `fromOrganization` are then unused. Where the admin's sign-in to the
   * organization has to be done again, they are sent to do it and the
   * addresses not yet invited are invited on coming back
   * (`OrganizationInvitations`), which needs `organizationId` and `selfId`. */
  throughDirectory?: boolean;
  organizationId?: string;
  selfId?: string;
  /** Told when at least one invitation was made. */
  onInvited?: () => void;
  onClose: () => void;
}

/** Invites people by e-mail: one invite per address, each good once, for a
 * week, and only for someone signed in with that address. A shareable link,
 * for anyone who has it, is the other way in, with its own expiry and number
 * of uses. The dialog opens on e-mail, except through the directory, where
 * it opens on the link: an e-mail invitation there shows no link to pass on.
 * A token is returned once, at creation, so any link the admin has to pass
 * on is shown here and nowhere else. */
export default function CreateInvitationDialog({
  open,
  tenantId,
  fromOrganization,
  workspaceName,
  emailEnabled,
  throughDirectory = false,
  organizationId = "",
  selfId = "",
  onInvited,
  onClose,
}: Props) {
  const firstView: View = { kind: throughDirectory ? "link" : "email" };
  const [view, setView] = useState<View>(firstView);
  // "member" is a role in both, of a workspace or of an organization;
  // "admin" only in the one and "org_admin" only in the other.
  const [role, setRole] = useState<TenantRole | OrganizationRole>("member");
  const [emails, setEmails] = useState<string[]>([]);
  const [typing, setTyping] = useState("");
  const [hours, setHours] = useState(DEFAULT_EXPIRY_HOURS);
  const [uses, setUses] = useState(DEFAULT_LINK_USES);
  const [domains, setDomains] = useState<string[]>([]);
  const [typingDomain, setTypingDomain] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleClose = useCallback(() => {
    setView({ kind: throughDirectory ? "link" : "email" });
    setRole("member");
    setEmails([]);
    setTyping("");
    setHours(DEFAULT_EXPIRY_HOURS);
    setUses(DEFAULT_LINK_USES);
    setDomains([]);
    setTypingDomain("");
    setError(null);
    onClose();
  }, [onClose, throughDirectory]);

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
    for (const [index, email] of allEmails.entries()) {
      try {
        if (throughDirectory) {
          const invitation = await inviteToOrganization(email, role as OrganizationRole);
          outcomes.push({ email, sentByDirectory: true, link: invitation.accept_url ?? null });
        } else {
          const created = await create({ role: role as TenantRole, email, ...EMAIL_INVITE });
          outcomes.push({ email, created, link: inviteUrl(window.location.origin, created.token) });
        }
      } catch (err) {
        if (throughDirectory && needsOrganizationSignIn(err)) {
          // Sent to sign in: this address and the ones after it are invited
          // on coming back. The page is left, so nothing more happens here.
          const change: InvitationChange = {
            invite: { emails: allEmails.slice(index), role: role as OrganizationRole },
          };
          signInThenMake(PENDING_INVITATION_KEY, change, organizationId, selfId, organizationToSignInTo(err));
          return;
        }
        outcomes.push({
          email,
          error: err instanceof Error ? err.message : "Could not create the invitation",
        });
      }
    }
    setSubmitting(false);
    const refused = outcomes.filter((o): o is Refused => "error" in o);
    if (refused.length === outcomes.length) {
      // Nothing was made: stay on the form, with what was typed, to fix and
      // send again (after signing in, where that was the reason).
      setError(
        refused.length === 1
          ? refused[0].error
          : refused.map((o) => `${o.email}: ${o.error}`).join("\n"),
      );
      return;
    }
    announceInvitationCreated();
    onInvited?.();
    setView({ kind: "emailsDone", outcomes });
  }, [allEmails, invalid.length, create, role, throughDirectory, organizationId, selfId, onInvited]);

  // Whatever is still in the domain box counts, as with the addresses.
  const allDomains = addEmails(domains, splitEmails(typingDomain));
  const invalidDomains = allDomains.filter((domain) => !LOOKS_LIKE_DOMAIN.test(domain));

  const createLink = useCallback(async () => {
    setSubmitting(true);
    setError(null);
    try {
      if (throughDirectory) {
        const made = await createOrganizationInviteLink({
          expires_in_hours: hours,
          uses_remaining: Number(uses),
          allowed_domains: allDomains.length > 0 ? allDomains : null,
        });
        setView({
          kind: "linkDone",
          link: inviteUrl(window.location.origin, made.token),
          summary: organizationLinkSummary(made),
        });
        onInvited?.();
      } else {
        const created = await create({
          role: role as TenantRole,
          email: null,
          expires_in_hours: hours,
          uses_remaining: Number(uses),
        });
        setView({
          kind: "linkDone",
          link: inviteUrl(window.location.origin, created.token),
          summary: linkSummary(created),
        });
      }
      announceInvitationCreated();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not create the link");
    } finally {
      setSubmitting(false);
    }
  }, [create, role, hours, uses, throughDirectory, allDomains, onInvited]);

  const maxUses = throughDirectory ? MAX_ORGANIZATION_LINK_USES : MAX_INVITATION_USES;
  const usesValid =
    Number.isInteger(Number(uses)) && Number(uses) > 0 && Number(uses) <= maxUses;
  const linkValid = usesValid && (!throughDirectory || invalidDomains.length === 0);

  const roleOptions = throughDirectory
    ? DIRECTORY_ROLES.map((r) => ({
        role: r.role as string,
        label: DIRECTORY_ROLE_LABELS[r.role],
        description: r.description,
      }))
    : WORKSPACE_ROLES.map((r) => ({ role: r.role as string, label: r.label, description: r.description }));
  const roleField = (
    <TextField
      select
      label="Role"
      value={role}
      onChange={(e) => setRole(e.target.value as TenantRole | OrganizationRole)}
      slotProps={{
        select: {
          renderValue: (value) => roleOptions.find((o) => o.role === value)?.label ?? String(value),
        },
      }}
    >
      {roleOptions.map((option) => (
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
        <X size={18} />
      </IconButton>
      <DialogTitle sx={{ pr: 8 }}>Invite users to {workspaceName}</DialogTitle>
      <DialogContent>
        {view.kind === "email" && (
          <Stack spacing={2} sx={{ pt: 1 }}>
            {error && (
              <Alert severity="error" sx={{ whiteSpace: "pre-line" }}>
                {error}
              </Alert>
            )}
            {!emailEnabled && !throughDirectory && (
              <Alert severity="info">
                Email isn't set up here, so nothing is sent: you'll get a link for each person to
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
            {throughDirectory && role === "org_admin" && (
              <Alert severity="warning">{ORG_ADMIN_BILLING_WARNING}</Alert>
            )}
          </Stack>
        )}

        {view.kind === "link" && (
          <Stack spacing={2} sx={{ pt: 1 }}>
            {error && <Alert severity="error">{error}</Alert>}
            {throughDirectory ? (
              // Always a Member: an Org Admin is invited by email, one person
              // at a time.
              <Typography variant="body2" sx={{
                color: "text.secondary"
              }}>
                Anyone who opens this link joins {workspaceName} as a Member. To make someone
                an Admin, invite them by email.
              </Typography>
            ) : (
              roleField
            )}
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
                {(throughDirectory ? ORGANIZATION_EXPIRY_CHOICES : EXPIRY_CHOICES).map((choice) => (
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
                helperText={usesValid ? undefined : `From 1 to ${maxUses}`}
                fullWidth
                slotProps={{
                  input: { endAdornment: <InputAdornment position="end">uses</InputAdornment> },
                  htmlInput: { min: 1, max: maxUses, "aria-label": "Uses" },
                }}
              />
            </Stack>
            {throughDirectory && (
              <Autocomplete
                multiple
                freeSolo
                options={[]}
                value={domains}
                inputValue={typingDomain}
                onInputChange={(_e, value, reason) => {
                  if (reason === "input" && /[\s,;]/.test(value)) {
                    const parts = value.split(/[\s,;]+/);
                    const rest = /[\s,;]$/.test(value) ? "" : (parts.pop() ?? "");
                    setDomains((current) => addEmails(current, parts.filter((p) => p !== "")));
                    setTypingDomain(rest);
                  } else {
                    setTypingDomain(value);
                  }
                }}
                onChange={(_e, value) =>
                  setDomains(addEmails([], (value as string[]).flatMap(splitEmails)))
                }
                onBlur={() => {
                  setDomains((current) => addEmails(current, splitEmails(typingDomain)));
                  setTypingDomain("");
                }}
                renderValue={(value, getItemProps) =>
                  value.map((domain, index) => {
                    const { key, ...itemProps } = getItemProps({ index });
                    return (
                      <Chip
                        key={key}
                        label={domain}
                        size="small"
                        color={LOOKS_LIKE_DOMAIN.test(domain) ? "default" : "error"}
                        {...itemProps}
                      />
                    );
                  })
                }
                renderInput={(params) => (
                  <TextField
                    {...params}
                    label="Limit to email domains (optional)"
                    placeholder={
                      domains.length === 0 ? "Anyone with the link" : "Add another domain…"
                    }
                    error={invalidDomains.length > 0}
                    helperText={
                      invalidDomains.length > 0
                        ? `Not an email domain: ${invalidDomains.join(", ")}`
                        : "Leave empty and anyone with the link can join. Add company.com to let in only people signed in with an address there."
                    }
                    slotProps={{
                      ...params.slotProps,
                      inputLabel: { shrink: true }
                    }}
                  />
                )}
              />
            )}
          </Stack>
        )}

        {view.kind === "linkDone" && (
          <Stack spacing={1.5} sx={{ pt: 1 }}>
            <CopyableLink label="Invite link" link={view.link} copyIcon={false} />
            <Typography variant="body2" sx={{
              color: "text.secondary"
            }}>
              {view.summary}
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
              startIcon={view.kind === "email" ? <LinkIcon size={18} /> : <Mail size={18} />}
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
                (view.kind === "email" ? allEmails.length === 0 || invalid.length > 0 : !linkValid)
              }
              startIcon={submitting ? <CircularProgress size={16} /> : undefined}
            >
              {view.kind === "link"
                ? "Create link"
                : emailEnabled || throughDirectory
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
        ) : view.kind === "emailsDone" && toShare(view.outcomes).length > 0 ? (
          <CopyThenDone
            label={toShare(view.outcomes).length > 1 ? "Copy all" : "Copy link"}
            text={
              toShare(view.outcomes).length > 1
                ? emailLinkPairs(toShare(view.outcomes))
                : toShare(view.outcomes)[0].link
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
    <Typography variant="body2" sx={{
      color: "text.secondary"
    }}>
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
        startIcon={<Copy size={18} />}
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
                  <Copy size={18} />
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
type Refused = Extract<EmailOutcome, { error: string }>;
type Directed = Extract<EmailOutcome, { sentByDirectory: true }>;

/** The invites made whose link the admin has to pass on: no mail here, or
 * the e-mail failed. */
function toPassOn(outcomes: EmailOutcome[]): Made[] {
  return outcomes.filter(
    (o): o is Made => "created" in o && o.created.email_delivery !== "sent",
  );
}

/** The organization invitations the account settings e-mailed and gave the
 * link of: the admin may send it too, in case the e-mail is slow or filtered. */
function directoryLinks(outcomes: EmailOutcome[]): { email: string; link: string }[] {
  return outcomes
    .filter((o): o is Directed => "sentByDirectory" in o)
    .flatMap((o) => (o.link === null ? [] : [{ email: o.email, link: o.link }]));
}

/** Every link the result offers to copy, the ones to pass on first. */
function toShare(outcomes: EmailOutcome[]): { email: string; link: string }[] {
  return [...toPassOn(outcomes), ...directoryLinks(outcomes)];
}

/** After sending: who was e-mailed, whose link the admin has to pass on, laid
 * out as a shareable link is, and what the server refused. */
function EmailOutcomes({ outcomes }: { outcomes: EmailOutcome[] }) {
  const sent = outcomes.filter(
    (o) => "sentByDirectory" in o || ("created" in o && o.created.email_delivery === "sent"),
  );
  const passOn = toPassOn(outcomes);
  const alsoShare = directoryLinks(outcomes);
  const refused = outcomes.filter((o): o is Refused => "error" in o);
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
      {alsoShare.length > 0 && (
        <Stack spacing={1.5}>
          {alsoShare.map((o) => (
            <CopyableLink key={o.email} label={o.email} link={o.link} />
          ))}
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            {alsoShare.length > 1
              ? "Emails can land in spam. You can also send each person their link yourself."
              : "Emails can land in spam. You can also send them this link yourself."}
          </Typography>
        </Stack>
      )}
      {passOn.length > 0 && (
        <Stack spacing={1.5}>
          {passOn.map((o) => (
            <CopyableLink key={o.email} label={o.email} link={o.link} />
          ))}
          {/* Made together, so they share their role and expiry. */}
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            {linkSummary(passOn[0].created, passOn.length > 1)}
          </Typography>
          <Typography variant="body2" color={failedToSend ? "error" : "text.secondary"}>
            {failedToSend
              ? passOn.length > 1
                ? "Some emails couldn't be sent. Send each person their link yourself; they're only shown here once."
                : "The email couldn't be sent. Send them their link yourself; it's only shown here once."
              : passOn.length > 1
                ? "Email isn't set up here, so nothing was sent. Send each person their link yourself; they're only shown here once."
                : "Email isn't set up here, so nothing was sent. Send them their link yourself; it's only shown here once."}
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
