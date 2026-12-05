import { Alert, AlertDescription } from '@switch-console/chat-ui/primitives/alert';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Checkbox } from '@switch-console/chat-ui/primitives/checkbox';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Input } from '@switch-console/chat-ui/primitives/input';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { CircleCheck, ExternalLink } from 'lucide-react';
import { useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useCloseGuard } from '@renderer/lib/modal/use-close-guard';
import { openExternalUrl } from '@renderer/lib/open-external';
import { RadioGroup, RadioGroupItem } from '@renderer/lib/ui/radio-group';
import type { CreatedGitHubApp } from '@shared/core/switch-servers/connector-apps';
import {
  isGitHubLogin,
  manifestSummary,
  onlyOwnerName,
  organizationHint,
  ownerMismatch,
} from './connector-apps';
import { useReloadConnectorApps } from './connector-apps-queries';

type Shown =
  | { kind: 'choose' }
  | { kind: 'waiting' }
  | { kind: 'done'; created: CreatedGitHubApp; asked: string | null };

/**
 * Setting up GitHub in one click: whose account the App goes on and what
 * Switch asks GitHub for, then GitHub's form in the browser, filled in.
 * The App's keys come back to Switch, never through this window.
 */
export function GitHubOneClick({
  serverId,
  service,
  publicUrl,
  onByHand,
  onSuccess,
  onClose,
}: {
  serverId: string;
  service: string;
  publicUrl: string;
  onByHand: () => void;
  onSuccess: (message: string) => void;
  onClose: () => void;
}) {
  const [shown, setShown] = useState<Shown>({ kind: 'choose' });
  const [owner, setOwner] = useState<'account' | 'organization'>('account');
  const [organization, setOrganization] = useState('');
  // A private App: ticked to start with for an organization, not for a person.
  const [onlyOwner, setOnlyOwner] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const reload = useReloadConnectorApps(serverId);
  const orgName = organization.trim();
  const ready = owner === 'account' || isGitHubLogin(orgName);
  useCloseGuard(shown.kind === 'waiting');

  const create = async () => {
    setShown({ kind: 'waiting' });
    setError(null);
    try {
      const asked = owner === 'organization' ? orgName : null;
      const { created } = await rpc.switchServers.createGitHubAppFromManifest({
        serverId,
        service,
        organization: asked,
        onlyOwner,
      });
      await reload();
      setShown({ kind: 'done', created, asked });
    } catch (cause) {
      setError(failureText(cause, 'Could not create the GitHub App.'));
      setShown({ kind: 'choose' });
    }
  };

  const cancel = () => {
    void rpc.switchServers.cancelGitHubAppManifest().then(reload);
    setShown({ kind: 'choose' });
  };

  if (shown.kind === 'waiting')
    return (
      <>
        <DialogHeader showCloseButton={false}>
          <DialogTitle>Set up GitHub</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="pt-0">
          <div role="status" className="flex items-center gap-3">
            <Spinner />
            <div className="text-sm">
              <p className="font-medium">Waiting for GitHub…</p>
              <p className="text-foreground-muted">
                Click Create GitHub App in the browser tab that opened.
              </p>
            </div>
          </div>
        </DialogContentArea>
        <DialogFooter>
          <Button variant="outline" onClick={cancel}>
            Cancel
          </Button>
        </DialogFooter>
      </>
    );

  if (shown.kind === 'done')
    return (
      <>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <CircleCheck className="size-5 text-foreground-success" />
            GitHub is set up
          </DialogTitle>
        </DialogHeader>
        <DialogContentArea className="pt-0">
          <p className="text-sm text-foreground-muted">
            {shown.created.name} was created on {shown.created.owner} and saved. People can connect
            GitHub now.
          </p>
          {ownerMismatch(shown.asked, shown.created.owner) && (
            <Alert variant="warning" className="mt-3">
              <AlertDescription>{ownerMismatch(shown.asked, shown.created.owner)}</AlertDescription>
            </Alert>
          )}
        </DialogContentArea>
        <DialogFooter>
          <Button
            variant="outline"
            onClick={() =>
              void openExternalUrl(shown.created.html_url, 'Could not open the App on GitHub')
            }
          >
            View on GitHub
            <ExternalLink className="size-3.5" />
          </Button>
          <Button onClick={() => onSuccess('GitHub is ready.')}>Done</Button>
        </DialogFooter>
      </>
    );

  return (
    <>
      <DialogHeader>
        <DialogTitle>Set up GitHub</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="space-y-4 pt-0">
        <p className="text-sm text-foreground-muted">
          Switch fills in GitHub’s form for you. Check it there and click Create. Switch saves the
          keys itself.
        </p>
        <fieldset className="space-y-2">
          <legend className="mb-2 text-sm font-medium">Who owns the App?</legend>
          <RadioGroup
            value={owner}
            onValueChange={(value) => {
              setOwner(value as 'account' | 'organization');
              setOnlyOwner(value === 'organization');
            }}
            className="gap-2"
          >
            <label className="flex items-center gap-2 text-sm">
              <RadioGroupItem value="account" />
              My GitHub account
            </label>
            <label className="flex items-center gap-2 text-sm">
              <RadioGroupItem value="organization" />
              An organization
            </label>
          </RadioGroup>
          {owner === 'organization' && (
            <div className="space-y-1.5 pt-1 pl-6">
              <div className="relative">
                <span
                  aria-hidden
                  className="pointer-events-none absolute inset-y-0 left-2.5 flex items-center text-sm text-foreground-muted"
                >
                  github.com/
                </span>
                <Input
                  className="pl-[5.75rem]"
                  aria-label="Organization"
                  placeholder="acme"
                  autoComplete="off"
                  spellCheck={false}
                  value={organization}
                  aria-invalid={(orgName !== '' && !isGitHubLogin(orgName)) || undefined}
                  onChange={(event) => setOrganization(event.target.value)}
                />
              </div>
              <p
                className={
                  orgName !== '' && !isGitHubLogin(orgName)
                    ? 'text-xs text-foreground-destructive'
                    : 'text-xs text-foreground-muted'
                }
              >
                {organizationHint(orgName)}
              </p>
            </div>
          )}
          <label className="mt-3 flex items-center gap-2 text-sm">
            <Checkbox
              checked={onlyOwner}
              onCheckedChange={(checked) => setOnlyOwner(checked === true)}
            />
            {onlyOwnerName(owner, orgName)} can install it
          </label>
        </fieldset>
        <dl className="divide-y divide-border rounded-md border border-border px-3 text-sm">
          {manifestSummary(
            publicUrl,
            onlyOwner ? onlyOwnerName(owner, orgName) : 'Any account'
          ).map((row) => (
            <div key={row.label} className="grid grid-cols-[9rem_minmax(0,1fr)] gap-x-3 py-2">
              <dt className="text-foreground-muted">{row.label}</dt>
              <dd>{row.value}</dd>
            </div>
          ))}
        </dl>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </DialogContentArea>
      <DialogFooter>
        <button
          type="button"
          className="mr-auto text-sm text-foreground underline underline-offset-2"
          onClick={onByHand}
        >
          Set up by hand instead
        </button>
        <Button variant="outline" onClick={onClose}>
          Cancel
        </Button>
        <Button disabled={!ready} onClick={() => void create()}>
          Create on GitHub
          <ExternalLink className="size-3.5" />
        </Button>
      </DialogFooter>
    </>
  );
}
