import { Alert, AlertDescription } from '@switch-console/chat-ui/primitives/alert';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { CircleCheck, ExternalLink } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { useCloseGuard } from '@renderer/lib/modal/use-close-guard';
import { openExternalUrl } from '@renderer/lib/open-external';
import type { GrantReach, GrantRepository } from '@shared/core/switch-servers/service-grants';
import { useReloadConnectors } from './connectors-queries';
import { dropNote, fixLabel, missingReasonLine, repositoryLabel } from './grant-trouble';

/**
 * Fixing a GitHub grant that no longer reaches every repository its owner
 * chose: each missing one with why, where on GitHub it is fixed, and Drop,
 * which asks in its row first. It is checked with GitHub again on opening and
 * whenever the window comes back into focus, as the owner returns from
 * GitHub; Switch asks GitHub at most every 30 seconds.
 */
export function FixGitHubAccessDialog({
  workspaceId,
  agentId,
  agentName,
  reach,
  onReconnect,
  onClose,
}: {
  workspaceId: string;
  agentId: string;
  agentName: string;
  /** The grant's reach as the page last read it, shown until the check answers. */
  reach: GrantReach;
  /** Sign in to GitHub again, for single sign-on. */
  onReconnect: () => void;
} & BaseModalProps) {
  const reload = useReloadConnectors(workspaceId);
  const [current, setCurrent] = useState(reach);
  const [checking, setChecking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The repository whose Drop waits on a second press.
  const [dropping, setDropping] = useState<number | null>(null);
  useCloseGuard(busy);

  const check = useCallback(async () => {
    setChecking(true);
    setError(null);
    try {
      const grant = await rpc.workspaces.checkServiceGrant({
        workspaceId,
        agentId,
        service: 'github',
      });
      if (grant.reach) setCurrent(grant.reach);
      await reload();
    } catch (cause) {
      setError(failureText(cause, "Couldn't check with GitHub just now."));
    } finally {
      setChecking(false);
    }
  }, [workspaceId, agentId, reload]);

  useEffect(() => {
    void check();
    const onFocus = () => void check();
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [check]);

  const drop = async (repository: GrantRepository) => {
    setBusy(true);
    setError(null);
    try {
      const grant = await rpc.workspaces.dropServiceGrantRepositories({
        workspaceId,
        agentId,
        service: 'github',
        repositoryIds: [repository.id],
      });
      setDropping(null);
      if (grant.reach) setCurrent(grant.reach);
      await reload();
    } catch (cause) {
      setError(failureText(cause, `Could not drop ${repositoryLabel(repository)}.`));
    } finally {
      setBusy(false);
    }
  };

  const missing = current.repositories.filter((repository) => repository.state === 'missing');
  const total = current.repositories.length;
  return (
    <>
      <DialogHeader showCloseButton={!busy}>
        <DialogTitle>Fix {agentName}&apos;s GitHub access</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="space-y-3 pt-0">
        {missing.length === 0 ? (
          <Alert className="border-border *:[svg]:text-foreground-success">
            <CircleCheck aria-hidden />
            <AlertDescription>
              {agentName} reaches every repository it was granted.
            </AlertDescription>
          </Alert>
        ) : (
          <p className="text-sm text-foreground-muted">
            {agentName} reaches {total - missing.length} of its {total} repositories. Fix the rest
            on GitHub, or drop them from the grant. Switch checks again when you come back.
          </p>
        )}
        {missing.length > 0 && (
          <div className="divide-y divide-border rounded-[10px] border border-border">
            {missing.map((repository) => {
              const fix = fixLabel(repository.reason);
              const confirming = dropping === repository.id;
              const fixUrl = repository.fix_url;
              return (
                <div
                  key={repository.id}
                  className="flex items-center gap-3 px-3.5 py-3"
                  data-testid={`missing-repository-${repository.id}`}
                >
                  <div className="min-w-0 flex-1">
                    <p
                      className="truncate text-sm font-medium text-foreground"
                      title={repositoryLabel(repository)}
                    >
                      {repositoryLabel(repository)}
                    </p>
                    <p className="text-xs text-foreground-muted">
                      {confirming ? dropNote(agentName) : missingReasonLine(repository)}
                    </p>
                  </div>
                  {confirming ? (
                    <div className="flex shrink-0 gap-1">
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={busy}
                        onClick={() => setDropping(null)}
                      >
                        Cancel
                      </Button>
                      <Button
                        size="sm"
                        variant="destructive"
                        disabled={busy}
                        onClick={() => void drop(repository)}
                      >
                        {busy && <Spinner />}
                        Drop
                      </Button>
                    </div>
                  ) : (
                    <div className="flex shrink-0 items-center gap-1">
                      {repository.reason === 'sso_hidden' && (
                        <Button size="sm" variant="outline" onClick={onReconnect}>
                          Reconnect and authorize
                        </Button>
                      )}
                      {fix && fixUrl && (
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => void openExternalUrl(fixUrl, 'Could not open GitHub')}
                        >
                          {fix} <ExternalLink className="size-3.5" />
                        </Button>
                      )}
                      <Button
                        size="sm"
                        variant="ghost"
                        className="text-foreground-muted"
                        disabled={busy}
                        onClick={() => setDropping(repository.id)}
                      >
                        Drop
                      </Button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" disabled={busy || checking} onClick={() => void check()}>
          {checking && <Spinner />}
          Check again
        </Button>
        <Button disabled={busy} onClick={onClose}>
          Done
        </Button>
      </DialogFooter>
    </>
  );
}
