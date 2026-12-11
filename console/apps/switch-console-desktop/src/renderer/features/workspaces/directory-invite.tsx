import { Alert, AlertDescription } from '@switch-console/chat-ui/primitives/alert';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Field, FieldGroup, FieldLabel } from '@switch-console/chat-ui/primitives/field';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@switch-console/chat-ui/primitives/select';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { ExternalLink, TriangleAlert } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { openServerPage } from '@renderer/features/switch-servers/open-server-page';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import {
  addEmails,
  EmailsField,
  LOOKS_LIKE_EMAIL,
  splitEmails,
} from '@renderer/features/workspaces/emails-field';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useModalContext } from '@renderer/lib/modal/modal-provider';
import { ConfirmButton } from '@renderer/lib/ui/confirm-button';
import { dashboardPageUrl } from '@shared/core/switch-servers/switch-servers';
import type { InvitingOrganization } from '@shared/core/workspaces/invitations';
import type { OrganizationRole, Workspace } from '@shared/core/workspaces/workspaces';
import { RpcError } from '@shared/lib/ipc/rpc-error';

/** The roles of an organization whose members come from its account settings,
 * named and described as the dashboard's invitation dialog names them. */
const DIRECTORY_ROLES: { role: OrganizationRole; label: string; description: string }[] = [
  { role: 'member', label: 'Viewer', description: 'Joins the organization and its workspace.' },
  {
    role: 'org_admin',
    label: 'Org Admin',
    description: 'Administers the organization and every workspace.',
  },
];

/** The dashboard's words for making someone Org Admin. */
const ORG_ADMIN_BILLING_WARNING =
  'This person also becomes Org Admin in Switch Trust, with billing permissions.';

/** The dashboard page where an organization's admins invite people, and sign in again to do it. */
const ORGANIZATION_USERS_PAGE = 'settings/org/users';

/** What became of one address: e-mailed by the organization's account settings, or refused. */
type Outcome = { email: string; sent: true } | { email: string; error: string };

type View = { kind: 'form' } | { kind: 'done'; outcomes: Outcome[] };

/**
 * Inviting people where the workspace's organization keeps its members in the
 * account every Switch product shares (WorkOS), as the dashboard does there:
 * by e-mail only, to the organization rather than the workspace, as a Viewer
 * or an Org Admin. That account sends the e-mail, and accepting it is the way
 * in, so there is no shareable link to make, copy or paste.
 *
 * Only its Org Admins invite, and only where changes made in Switch reach that
 * account; anyone else is told where people are added instead. Where the
 * account asks the admin to sign in again first, the dashboard is offered,
 * which sends them through that sign-in to the organization.
 */
export const DirectoryInvite = observer(function DirectoryInvite({
  workspace,
  organization,
  onClose,
}: {
  workspace: Workspace;
  organization: InvitingOrganization;
  onClose: () => void;
}) {
  const { setCloseGuard } = useModalContext();
  const server = switchServersStore.serverById(workspace.serverId);
  const [view, setView] = useState<View>({ kind: 'form' });
  const [emails, setEmails] = useState<string[]>([]);
  const [typing, setTyping] = useState('');
  const [role, setRole] = useState<OrganizationRole>('member');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [signInNeeded, setSignInNeeded] = useState(false);

  const title = <DialogTitle>Invite users to {organization.name}</DialogTitle>;
  const openDashboard =
    server === null
      ? null
      : () =>
          void openServerPage(
            server.id,
            dashboardPageUrl(server, ORGANIZATION_USERS_PAGE, workspace.tenantId)
          );

  if (!organization.administers || !organization.directoryTakesChanges) {
    return (
      <>
        <DialogHeader showCloseButton={false}>{title}</DialogHeader>
        <DialogContentArea className="pt-0">
          <p className="text-sm text-foreground-muted">
            {organization.administers
              ? 'This organization’s users, and who is its admin, come from your organization’s account settings. Add people and make someone an organization admin there; the change shows here shortly.'
              : `People join ${organization.name} through an invitation email from one of its Org Admins. Ask an admin of your organization to invite them.`}
          </p>
        </DialogContentArea>
        <DialogFooter>
          <Button onClick={onClose}>Close</Button>
        </DialogFooter>
      </>
    );
  }

  // Whatever is still in the box counts, so nobody has to press Enter first.
  const allEmails = addEmails(emails, splitEmails(typing));
  const invalid = allEmails.filter((email) => !LOOKS_LIKE_EMAIL.test(email));

  const sendInvites = async () => {
    if (submitting || allEmails.length === 0 || invalid.length > 0) return;
    setSubmitting(true);
    setCloseGuard(true);
    setError(null);
    setSignInNeeded(false);
    const outcomes: Outcome[] = [];
    // One at a time, in the order typed, which is the order shown.
    for (const [index, email] of allEmails.entries()) {
      try {
        await rpc.workspaces.inviteToOrganization({ workspaceId: workspace.id, email, role });
        outcomes.push({ email, sent: true });
      } catch (cause) {
        if (cause instanceof RpcError && cause.code === 'DirectorySignInRequiredError') {
          // Every address after this one would be refused the same way: they
          // stay in the box, for after signing in.
          const sent = outcomes.map((o) => o.email);
          setEmails(() => allEmails.slice(index));
          setTyping('');
          setError(
            (sent.length > 0 ? `Invited ${sent.join(', ')}. ` : '') +
              failureText(cause, 'Sign in again to invite people.')
          );
          setSignInNeeded(true);
          setSubmitting(false);
          setCloseGuard(false);
          return;
        }
        outcomes.push({ email, error: failureText(cause, 'Could not create the invitation.') });
      }
    }
    setSubmitting(false);
    setCloseGuard(false);
    const refused = outcomes.filter((o): o is Extract<Outcome, { error: string }> => 'error' in o);
    if (refused.length === outcomes.length) {
      // Nothing was made: stay on the form, with what was typed, to fix and send again.
      setError(
        refused.length === 1
          ? refused[0]!.error
          : refused.map((o) => `${o.email}: ${o.error}`).join('\n')
      );
      return;
    }
    setView({ kind: 'done', outcomes });
  };

  const startAgain = () => {
    setView({ kind: 'form' });
    setEmails(() => []);
    setTyping('');
    setError(null);
    setSignInNeeded(false);
  };

  if (view.kind === 'done') {
    const sent = view.outcomes.filter((o) => 'sent' in o);
    const refused = view.outcomes.filter(
      (o): o is Extract<Outcome, { error: string }> => 'error' in o
    );
    return (
      <>
        <DialogHeader showCloseButton={false}>{title}</DialogHeader>
        <DialogContentArea className="flex flex-col gap-3 pt-0">
          <Alert variant="default">
            <AlertDescription>
              {sent.length === 1
                ? `Invite emailed to ${sent[0]!.email}.`
                : `Invites emailed to ${sent.length} people: ${sent.map((o) => o.email).join(', ')}.`}
            </AlertDescription>
          </Alert>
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
        </DialogContentArea>
        <DialogFooter>
          <Button variant="outline" onClick={startAgain}>
            Invite more people
          </Button>
          <Button onClick={onClose}>Done</Button>
        </DialogFooter>
      </>
    );
  }

  const chosen = DIRECTORY_ROLES.find((r) => r.role === role)!;
  return (
    <>
      <DialogHeader showCloseButton={false}>{title}</DialogHeader>
      <DialogContentArea className="flex flex-col gap-6 pt-0">
        <FieldGroup>
          <EmailsField
            id="invite-organization-email"
            emails={emails}
            setEmails={setEmails}
            typing={typing}
            setTyping={setTyping}
            invalid={invalid}
            disabled={submitting}
            onSubmit={() => void sendInvites()}
          />
          <Field>
            <FieldLabel>Role</FieldLabel>
            <Select
              value={role}
              onValueChange={(value) => value && setRole(value as OrganizationRole)}
              disabled={submitting}
            >
              <SelectTrigger aria-label="Role">
                <SelectValue>{chosen.label}</SelectValue>
              </SelectTrigger>
              <SelectContent>
                {DIRECTORY_ROLES.map((r) => (
                  <SelectItem key={r.role} value={r.role}>
                    <span className="flex flex-col">
                      <span>{r.label}</span>
                      <span className="text-xs text-foreground-muted">{r.description}</span>
                    </span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </Field>
          {role === 'org_admin' && (
            <Alert variant="warning">
              <TriangleAlert />
              <AlertDescription>{ORG_ADMIN_BILLING_WARNING}</AlertDescription>
            </Alert>
          )}
          {error && (
            <p role="alert" className="text-xs whitespace-pre-line text-destructive">
              {error}
            </p>
          )}
        </FieldGroup>
      </DialogContentArea>
      <DialogFooter>
        {signInNeeded && openDashboard && (
          <Button variant="ghost" className="mr-auto" onClick={openDashboard}>
            <ExternalLink className="size-4" />
            Invite from the web dashboard
          </Button>
        )}
        <Button variant="outline" onClick={onClose} disabled={submitting}>
          Close
        </Button>
        <ConfirmButton
          onClick={() => void sendInvites()}
          disabled={submitting || allEmails.length === 0 || invalid.length > 0}
        >
          {submitting && <Spinner className="size-3.5" />}
          {allEmails.length > 1 ? 'Send invites' : 'Send invite'}
        </ConfirmButton>
      </DialogFooter>
    </>
  );
});
