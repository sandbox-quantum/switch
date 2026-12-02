import { AbsoluteTime } from '@switch-console/chat-ui/primitives/absolute-time';
import { Alert, AlertDescription } from '@switch-console/chat-ui/primitives/alert';
import { Badge } from '@switch-console/chat-ui/primitives/badge';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { CopyButton } from '@switch-console/chat-ui/primitives/copy-button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import {
  Field,
  FieldDescription,
  FieldGroup,
  FieldLabel,
} from '@switch-console/chat-ui/primitives/field';
import { Input } from '@switch-console/chat-ui/primitives/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@switch-console/chat-ui/primitives/select';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery, useQueryClient, type UseQueryResult } from '@tanstack/react-query';
import { Check, ChevronLeft, Copy, Link2, TriangleAlert, X } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { useEffect, useRef, useState } from 'react';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { JoinDomainsSection } from '@renderer/features/workspaces/join-domains-section';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useModalContext, type BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { ConfirmButton } from '@renderer/lib/ui/confirm-button';
import { runsOnThisComputer } from '@shared/core/switch-servers/switch-servers';
import {
  invitationStatus,
  type CreatedInvitation,
  type Invitation,
  type InvitationStatus,
  type WorkspaceInvitations,
} from '@shared/core/workspaces/invitations';
import type { WorkspaceRole } from '@shared/core/workspaces/workspaces';

type InvitePeopleModalArgs = {
  /** The workspace to invite to. Its admins are the only ones offered this. */
  workspaceId: string;
};

type Props = BaseModalProps<void> & InvitePeopleModalArgs;

const EXPIRY_CHOICES = [
  { hours: 24, label: '1 day' },
  { hours: 168, label: '7 days' },
  { hours: 720, label: '30 days' },
  { hours: 2160, label: '90 days' },
] as const;

/** Mirrors `MAX_INVITATION_USES` in the server's invitation schema. */
const MAX_INVITATION_USES = 100;
const DEFAULT_LINK_USES = '10';

/** An e-mail invite is for one person, once, for a week: nothing to choose. */
const EMAIL_INVITE = { expiresInHours: 168, usesRemaining: 1 } as const;

// Loose on purpose: the server has the last word on what an address is.
const LOOKS_LIKE_EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

const ROLE_LABEL: Record<WorkspaceRole, string> = {
  member: 'Member',
  admin: 'Admin',
};

/** What to call a status: an e-mail invite that was used was accepted, a
 * shareable link that was used ran out of uses. */
function statusLabel(invitation: Invitation, status: InvitationStatus): string {
  switch (status) {
    case 'active':
      return 'Active';
    case 'revoked':
      return 'Revoked';
    case 'expired':
      return 'Expired';
    case 'used':
      return invitation.email === null ? 'Used up' : 'Accepted';
  }
}

/** The addresses in what was typed or pasted: separated by commas,
 * semicolons or white space. */
export function splitEmails(text: string): string[] {
  return text
    .split(/[\s,;]+/)
    .map((part) => part.trim())
    .filter((part) => part !== '');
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

/** What became of one address: invited, or refused by the server. */
type EmailOutcome =
  | { email: string; created: CreatedInvitation }
  | { email: string; error: string };

type View =
  | { kind: 'email' }
  | { kind: 'link' }
  | { kind: 'emailsDone'; outcomes: EmailOutcome[] }
  | { kind: 'linkDone'; created: CreatedInvitation };

/**
 * Invite people to a workspace, and see who has been invited.
 *
 * The same invitations the server's dashboard makes, so one made here can be
 * revoked there and the other way round. By default it invites by e-mail: one
 * invite per address, each good once, for a week, and only for someone signed
 * in with that address. A shareable link, for anyone who has it, is the other
 * way in, with its own expiry and number of uses. A link is shown once, on
 * creation — the server keeps only a hash of it — so any link the admin has to
 * pass on is shown here and nowhere else.
 *
 * On a server running on this computer it says why there is nothing to offer
 * instead: nobody elsewhere can reach that server.
 */
export const InvitePeopleModal = observer(function InvitePeopleModal({
  workspaceId,
  onClose,
}: Props) {
  const { setCloseGuard } = useModalContext();
  const queryClient = useQueryClient();
  const workspace = workspacesStore.byId(workspaceId);
  const server = workspace ? switchServersStore.serverById(workspace.serverId) : null;
  const onThisComputer = server !== null && runsOnThisComputer(server);
  const queryKey = ['workspace-invitations', workspaceId];

  const query = useQuery({
    queryKey,
    queryFn: () => rpc.workspaces.listInvitations(workspaceId),
    enabled: !onThisComputer,
  });
  const emailEnabled = query.data?.emailEnabled;

  const [view, setView] = useState<View>({ kind: 'email' });
  const [emails, setEmails] = useState<string[]>([]);
  const [typing, setTyping] = useState('');
  const [role, setRole] = useState<WorkspaceRole>('member');
  const [expiresInHours, setExpiresInHours] = useState<number>(168);
  const [uses, setUses] = useState(DEFAULT_LINK_USES);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [revoking, setRevoking] = useState<string | null>(null);
  const [revokeError, setRevokeError] = useState<string | null>(null);
  const emailInput = useRef<HTMLInputElement>(null);

  // Re-read on a timer so an invitation that lapses while the modal is open
  // stops showing as active and stops offering Revoke.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  if (workspace === null) {
    return (
      <>
        <DialogHeader showCloseButton={false}>
          <DialogTitle>Invite people</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="pt-0">
          <p className="text-sm text-destructive">
            That workspace is no longer held on this computer.
          </p>
        </DialogContentArea>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            Close
          </Button>
        </DialogFooter>
      </>
    );
  }

  if (onThisComputer) {
    return (
      <>
        <DialogHeader showCloseButton={false}>
          <DialogTitle>Invite people to {workspace.name}</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="pt-0">
          <p className="text-sm text-foreground-muted">
            {workspace.name} is on a Switch server running on this computer. People elsewhere can’t
            reach it, so an invitation would lead them nowhere. To work with others, use a Switch
            server they can reach too.
          </p>
        </DialogContentArea>
        <DialogFooter>
          <Button onClick={onClose}>Close</Button>
        </DialogFooter>
      </>
    );
  }

  const roles: WorkspaceRole[] = ['member', 'admin'];
  // Whatever is still in the box counts, so nobody has to press Enter first.
  const allEmails = addEmails(emails, splitEmails(typing));
  const invalid = allEmails.filter((email) => !LOOKS_LIKE_EMAIL.test(email));
  const usesNumber = Number(uses);
  const usesValid =
    Number.isInteger(usesNumber) && usesNumber > 0 && usesNumber <= MAX_INVITATION_USES;
  const sends = emailEnabled === true;

  const takeTyped = (value: string) => {
    // A separator typed, or a list pasted, turns into chips.
    if (/[\s,;]/.test(value)) {
      const parts = value.split(/[\s,;]+/);
      const rest = /[\s,;]$/.test(value) ? '' : (parts.pop() ?? '');
      setEmails((current) =>
        addEmails(
          current,
          parts.filter((p) => p !== '')
        )
      );
      setTyping(rest);
    } else {
      setTyping(value);
    }
  };

  const sendInvites = async () => {
    if (submitting || allEmails.length === 0 || invalid.length > 0) return;
    setSubmitting(true);
    setCloseGuard(true);
    setError(null);
    const outcomes: EmailOutcome[] = [];
    // One at a time: the server counts each against the workspace's daily
    // e-mail limit, and the order it answers in is the order shown.
    for (const email of allEmails) {
      try {
        const created = await rpc.workspaces.createInvitation({
          workspaceId,
          role,
          email,
          ...EMAIL_INVITE,
        });
        outcomes.push({ email, created });
      } catch (cause) {
        outcomes.push({
          email,
          error: failureText(cause, 'Could not create the invitation.'),
        });
      }
    }
    if (outcomes.some((outcome) => 'created' in outcome))
      await queryClient.invalidateQueries({ queryKey });
    setSubmitting(false);
    setCloseGuard(false);
    setView({ kind: 'emailsDone', outcomes });
  };

  const createLink = async () => {
    if (submitting || !usesValid) return;
    setSubmitting(true);
    setCloseGuard(true);
    setError(null);
    try {
      const created = await rpc.workspaces.createInvitation({
        workspaceId,
        role,
        email: null,
        expiresInHours,
        usesRemaining: usesNumber,
      });
      setView({ kind: 'linkDone', created });
      await queryClient.invalidateQueries({ queryKey });
    } catch (cause) {
      setError(failureText(cause, `${workspace.name} could not create the link.`));
    } finally {
      setSubmitting(false);
      setCloseGuard(false);
    }
  };

  const startAgain = () => {
    setView({ kind: 'email' });
    setEmails([]);
    setTyping('');
    setError(null);
  };

  const switchTo = (kind: 'email' | 'link') => {
    setError(null);
    setView({ kind });
  };

  const revoke = async (invitation: Invitation) => {
    setRevoking(invitation.id);
    setRevokeError(null);
    try {
      await rpc.workspaces.revokeInvitation({
        workspaceId,
        invitationId: invitation.id,
      });
      await queryClient.invalidateQueries({ queryKey });
    } catch (cause) {
      setRevokeError(failureText(cause, 'Could not revoke the invitation.'));
    } finally {
      setRevoking(null);
    }
  };

  /** A fresh invite to the same address and role, and the old one revoked if
   * it still worked. Made first: if making it fails, the old one stands. Its
   * outcome shows as one sent from the form, with the link when not e-mailed. */
  const resend = async (invitation: Invitation) => {
    if (invitation.email === null) return;
    const email = invitation.email;
    setRevoking(invitation.id);
    setRevokeError(null);
    try {
      const created = await rpc.workspaces.createInvitation({
        workspaceId,
        role: invitation.role,
        email,
        ...EMAIL_INVITE,
      });
      if (invitationStatus(invitation, Date.now()) === 'active')
        await rpc.workspaces.revokeInvitation({ workspaceId, invitationId: invitation.id });
      setView({ kind: 'emailsDone', outcomes: [{ email, created }] });
    } catch (cause) {
      setRevokeError(failureText(cause, `Could not resend the invite to ${email}.`));
    } finally {
      setRevoking(null);
      await queryClient.invalidateQueries({ queryKey });
    }
  };

  const roleField = (
    <Field>
      <FieldLabel>Role</FieldLabel>
      <Select
        value={role}
        onValueChange={(value) => value && setRole(value as WorkspaceRole)}
        disabled={submitting}
      >
        <SelectTrigger aria-label="Role">
          <SelectValue>{ROLE_LABEL[role]}</SelectValue>
        </SelectTrigger>
        <SelectContent>
          {roles.map((r) => (
            <SelectItem key={r} value={r}>
              {ROLE_LABEL[r]}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </Field>
  );

  return (
    <>
      <DialogHeader showCloseButton={false}>
        <DialogTitle>Invite people to {workspace.name}</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="flex flex-col gap-6 pt-0">
        {view.kind === 'email' && (
          <FieldGroup>
            {emailEnabled === false && (
              <Alert variant="warning">
                <TriangleAlert />
                <AlertDescription>
                  Email isn’t set up on this server, so nothing is sent: you’ll get a link for each
                  person to send them yourself.
                </AlertDescription>
              </Alert>
            )}
            {emailEnabled === null && (
              <Alert variant="warning">
                <TriangleAlert />
                <AlertDescription>
                  This server does not email invitations, so you’ll get a link for each person to
                  send them yourself.
                </AlertDescription>
              </Alert>
            )}
            <Field>
              <FieldLabel htmlFor="invite-people-email">Emails</FieldLabel>
              <div
                className="border-input focus-within:ring-ring/50 flex min-h-9 flex-wrap items-center gap-1.5 rounded-md border px-2 py-1.5 focus-within:ring-2"
                onClick={() => emailInput.current?.focus()}
              >
                {emails.map((email) => (
                  <Badge
                    key={email}
                    variant={LOOKS_LIKE_EMAIL.test(email) ? 'outline' : 'destructive'}
                    data-testid="invite-email-chip"
                    className="gap-1"
                  >
                    {email}
                    <button
                      type="button"
                      aria-label={`Remove ${email}`}
                      onClick={() => setEmails((current) => current.filter((e) => e !== email))}
                      disabled={submitting}
                    >
                      <X className="size-3" />
                    </button>
                  </Badge>
                ))}
                <input
                  ref={emailInput}
                  id="invite-people-email"
                  type="text"
                  inputMode="email"
                  className="min-w-40 flex-1 bg-transparent py-0.5 text-sm outline-none placeholder:text-foreground-muted"
                  value={typing}
                  onChange={(e) => takeTyped(e.target.value)}
                  onBlur={() => {
                    setEmails((current) => addEmails(current, splitEmails(typing)));
                    setTyping('');
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      if (typing.trim() !== '') takeTyped(`${typing} `);
                      else void sendInvites();
                    } else if (e.key === 'Backspace' && typing === '' && emails.length > 0) {
                      setEmails((current) => current.slice(0, -1));
                    }
                  }}
                  placeholder={emails.length === 0 ? 'name@example.com' : 'Add another email…'}
                  autoFocus
                  disabled={submitting}
                />
              </div>
              {invalid.length > 0 && (
                <FieldDescription>
                  <span className="text-destructive">
                    Not an email address: {invalid.join(', ')}
                  </span>
                </FieldDescription>
              )}
            </Field>
            {roleField}
            {error && (
              <p role="alert" className="text-xs text-destructive">
                {error}
              </p>
            )}
          </FieldGroup>
        )}

        {view.kind === 'link' && (
          <FieldGroup>
            {roleField}
            <div className="grid grid-cols-2 gap-3">
              <Field>
                <FieldLabel>Link expires after</FieldLabel>
                <Select
                  value={String(expiresInHours)}
                  onValueChange={(value) => value && setExpiresInHours(Number(value))}
                  disabled={submitting}
                >
                  <SelectTrigger aria-label="Link expires after">
                    <SelectValue>
                      {EXPIRY_CHOICES.find((c) => c.hours === expiresInHours)?.label}
                    </SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    {EXPIRY_CHOICES.map((c) => (
                      <SelectItem key={c.hours} value={String(c.hours)}>
                        {c.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field>
                <FieldLabel htmlFor="invite-people-uses" className="invisible">
                  Uses
                </FieldLabel>
                <div className="relative">
                  <Input
                    id="invite-people-uses"
                    type="number"
                    min={1}
                    max={MAX_INVITATION_USES}
                    value={uses}
                    onChange={(e) => setUses(e.target.value)}
                    disabled={submitting}
                    className="pr-12"
                  />
                  <span className="pointer-events-none absolute top-1/2 right-3 -translate-y-1/2 text-sm text-foreground-muted">
                    uses
                  </span>
                </div>
              </Field>
            </div>
            {!usesValid && (
              <p className="text-xs text-destructive">
                Uses must be a whole number from 1 to {MAX_INVITATION_USES}.
              </p>
            )}
            {error && (
              <p role="alert" className="text-xs text-destructive">
                {error}
              </p>
            )}
          </FieldGroup>
        )}

        {view.kind === 'linkDone' && (
          <div className="flex flex-col gap-2">
            <CopyableLink
              id="invite-people-link"
              label="Invite link"
              link={view.created.link}
              copyIcon={false}
            />
            <p className="text-sm text-foreground-muted">{linkSummary(view.created.invitation)}</p>
            <ShownOnceNote />
          </div>
        )}

        {view.kind === 'emailsDone' && <EmailOutcomes outcomes={view.outcomes} />}

        <section className="flex flex-col gap-2">
          <h3 className="text-sm font-medium">Invitations</h3>
          <InvitationList
            query={query}
            now={now}
            revoking={revoking}
            onRevoke={(invitation) => void revoke(invitation)}
            onResend={(invitation) => void resend(invitation)}
          />
          {revokeError && (
            <p role="alert" className="text-xs text-destructive">
              {revokeError}
            </p>
          )}
        </section>

        <JoinDomainsSection workspaceId={workspaceId} />
      </DialogContentArea>
      <DialogFooter>
        {view.kind === 'email' || view.kind === 'link' ? (
          <>
            <Button
              variant="ghost"
              className="mr-auto"
              onClick={() => switchTo(view.kind === 'email' ? 'link' : 'email')}
              disabled={submitting}
            >
              {view.kind === 'email' ? (
                <>
                  <Link2 className="size-4" />
                  Get a shareable link
                </>
              ) : (
                <>
                  <ChevronLeft className="size-4" />
                  Invite by email
                </>
              )}
            </Button>
            <Button variant="outline" onClick={onClose} disabled={submitting}>
              Close
            </Button>
            {view.kind === 'email' ? (
              <ConfirmButton
                onClick={() => void sendInvites()}
                disabled={submitting || allEmails.length === 0 || invalid.length > 0}
              >
                {submitting && <Spinner className="size-3.5" />}
                {sends
                  ? allEmails.length > 1
                    ? 'Send invites'
                    : 'Send invite'
                  : allEmails.length > 1
                    ? 'Create invites'
                    : 'Create invite'}
              </ConfirmButton>
            ) : (
              <ConfirmButton onClick={() => void createLink()} disabled={submitting || !usesValid}>
                {submitting && <Spinner className="size-3.5" />}
                Create link
              </ConfirmButton>
            )}
          </>
        ) : view.kind === 'linkDone' ? (
          <CopyThenDone text={view.created.link} onDone={onClose} />
        ) : view.kind === 'emailsDone' && toPassOn(view.outcomes).length > 0 ? (
          <>
            <Button variant="ghost" className="mr-auto" onClick={startAgain}>
              Invite more people
            </Button>
            <CopyThenDone
              label={toPassOn(view.outcomes).length > 1 ? 'Copy all' : 'Copy link'}
              text={
                toPassOn(view.outcomes).length > 1
                  ? emailLinkPairs(
                      toPassOn(view.outcomes).map((o) => ({ email: o.email, link: o.created.link }))
                    )
                  : toPassOn(view.outcomes)[0]!.created.link
              }
              onDone={onClose}
            />
          </>
        ) : (
          <>
            <Button variant="outline" onClick={startAgain}>
              Invite more people
            </Button>
            <Button onClick={onClose}>Done</Button>
          </>
        )}
      </DialogFooter>
    </>
  );
});

const SHORT_DATE = new Intl.DateTimeFormat('en-GB', {
  day: 'numeric',
  month: 'short',
  year: 'numeric',
});

/** What an invite grants, said under its link: "Joins as Member · Expires
 * 9 Dec 2026 · 10 uses". Uses only for a shareable link: an e-mail invite is
 * for one person. Said of several invites at once, "Join as". */
function linkSummary(invitation: Invitation, several = false): string {
  const parts = [
    `${several ? 'Join' : 'Joins'} as ${ROLE_LABEL[invitation.role]}`,
    `Expires ${SHORT_DATE.format(new Date(invitation.expiresAt))}`,
  ];
  if (invitation.email === null)
    parts.push(invitation.usesRemaining === 1 ? '1 use' : `${invitation.usesRemaining} uses`);
  return parts.join(' · ');
}

/** Each address with its link, one pair a line, to paste into a message. */
export function emailLinkPairs(pairs: { email: string; link: string }[]): string {
  return pairs.map((pair) => `${pair.email} - ${pair.link}`).join('\n');
}

/** The server keeps only a hash of a link, so it can't be shown again. */
function ShownOnceNote({ several = false }: { several?: boolean }) {
  return (
    <p className="text-sm text-foreground-muted">
      {several
        ? 'Shown once. Copy them before you close this.'
        : 'Shown once. Copy it before you close this.'}
    </p>
  );
}

/** The buttons once links are made: copying them is the main action until
 * it is done, then "Done" is. */
function CopyThenDone({
  text,
  label = 'Copy link',
  onDone,
}: {
  text: string;
  label?: string;
  onDone: () => void;
}) {
  const [copied, setCopied] = useState(false);
  return (
    <>
      <Button variant={copied ? 'default' : 'outline'} onClick={onDone}>
        Done
      </Button>
      <Button
        variant={copied ? 'outline' : 'default'}
        onClick={() =>
          void navigator.clipboard.writeText(text).then(() => {
            setCopied(true);
          })
        }
      >
        {copied ? <Check className="size-4" /> : <Copy className="size-4" />}
        {copied ? 'Copied' : label}
      </Button>
    </>
  );
}

function CopyableLink({
  id,
  label,
  link,
  copyIcon = true,
}: {
  id: string;
  label: string;
  link: string;
  /** Off where a "Copy link" button already copies this one link. */
  copyIcon?: boolean;
}) {
  return (
    <Field>
      <FieldLabel htmlFor={id}>{label}</FieldLabel>
      <div className="flex items-center gap-1">
        <Input id={id} value={link} readOnly onFocus={(e) => e.currentTarget.select()} />
        {copyIcon && <CopyButton value={link} />}
      </div>
    </Field>
  );
}

type Made = Extract<EmailOutcome, { created: CreatedInvitation }>;

/** The invites made whose link the admin has to pass on: no mail here, or
 * the e-mail failed. */
function toPassOn(outcomes: EmailOutcome[]): Made[] {
  return outcomes.filter((o): o is Made => 'created' in o && o.created.emailDelivery !== 'sent');
}

/** After sending: who was e-mailed, whose link the admin has to pass on, laid
 * out as a shareable link is, and what the server refused. */
function EmailOutcomes({ outcomes }: { outcomes: EmailOutcome[] }) {
  const sent = outcomes.filter(
    (o): o is Made => 'created' in o && o.created.emailDelivery === 'sent'
  );
  const passOn = toPassOn(outcomes);
  const refused = outcomes.filter(
    (o): o is Extract<EmailOutcome, { error: string }> => 'error' in o
  );
  const failedToSend = passOn.some((o) => o.created.emailDelivery === 'failed');
  return (
    <div className="flex flex-col gap-3">
      {sent.length > 0 && (
        <Alert variant="default">
          <AlertDescription>
            {sent.length === 1
              ? `Invite emailed to ${sent[0]!.email}.`
              : `Invites emailed to ${sent.length} people: ${sent.map((o) => o.email).join(', ')}.`}
          </AlertDescription>
        </Alert>
      )}
      {passOn.length > 0 && (
        <div className="flex flex-col gap-2">
          {passOn.map((o, index) => (
            <CopyableLink
              key={o.email}
              id={`invite-people-link-${index}`}
              label={o.email}
              link={o.created.link}
            />
          ))}
          {/* Made together, so they share their role and expiry. */}
          <p className="text-sm text-foreground-muted">
            {linkSummary(passOn[0]!.created.invitation, passOn.length > 1)}
          </p>
          <p
            className={failedToSend ? 'text-sm text-destructive' : 'text-sm text-foreground-muted'}
          >
            {failedToSend
              ? passOn.length > 1
                ? 'Some emails couldn’t be sent. Send each person their link yourself; they’re only shown here once.'
                : 'The email couldn’t be sent. Send them their link yourself; it’s only shown here once.'
              : passOn.length > 1
                ? 'Email isn’t set up on this server, so nothing was sent. Send each person their link yourself; they’re only shown here once.'
                : 'Email isn’t set up on this server, so nothing was sent. Send them their link yourself; it’s only shown here once.'}
          </p>
        </div>
      )}
      {refused.length > 0 && (
        <div role="alert" className="flex flex-col gap-1 text-xs text-destructive">
          <span>
            {refused.length === 1 ? 'This invite wasn’t made:' : 'These invites weren’t made:'}
          </span>
          {refused.map((o) => (
            <span key={o.email}>
              {o.email}: {o.error}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

function InvitationList({
  query,
  now,
  revoking,
  onRevoke,
  onResend,
}: {
  query: UseQueryResult<WorkspaceInvitations>;
  now: number;
  /** The invitation being revoked or resent, which holds the other buttons. */
  revoking: string | null;
  onRevoke: (invitation: Invitation) => void;
  onResend: (invitation: Invitation) => void;
}) {
  if (query.isPending) {
    return (
      <div className="flex items-center gap-2 text-xs text-foreground-muted">
        <Spinner className="size-3" />
        Loading invitations…
      </div>
    );
  }
  if (query.isError) {
    return (
      <p role="alert" className="text-xs text-destructive">
        {failureText(query.error, 'Could not load the invitations.')}{' '}
        <button type="button" className="underline" onClick={() => void query.refetch()}>
          Try again
        </button>
      </p>
    );
  }
  const invitations = query.data.invitations;
  if (invitations.length === 0) {
    return <p className="text-xs text-foreground-muted">Nobody has been invited yet.</p>;
  }
  return (
    <ul className="flex max-h-56 flex-col divide-y divide-border overflow-auto rounded-lg border border-border">
      {invitations.map((invitation) => {
        const status = invitationStatus(invitation, now);
        return (
          <li
            key={invitation.id}
            data-testid="invitation-row"
            className="flex items-center gap-3 px-3 py-2 text-xs"
          >
            <span className="min-w-0 flex-1 truncate text-foreground">
              {invitation.email ?? 'Shareable link'}
            </span>
            <span className="text-foreground-muted">{ROLE_LABEL[invitation.role]}</span>
            <Badge variant={status === 'active' ? 'outline' : 'secondary'}>
              {statusLabel(invitation, status)}
            </Badge>
            <span className="w-24 text-foreground-muted">
              {status === 'active' ? (
                <>
                  until <AbsoluteTime value={invitation.expiresAt} />
                </>
              ) : null}
            </span>
            <span className="flex w-36 justify-end">
              {invitation.email !== null && (status === 'active' || status === 'expired') && (
                <Button
                  variant="ghost"
                  size="sm"
                  disabled={revoking !== null}
                  onClick={() => onResend(invitation)}
                >
                  Resend
                </Button>
              )}
              {status === 'active' && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="text-destructive"
                  disabled={revoking !== null}
                  onClick={() => onRevoke(invitation)}
                >
                  {revoking === invitation.id ? 'Revoking…' : 'Revoke'}
                </Button>
              )}
            </span>
          </li>
        );
      })}
    </ul>
  );
}
