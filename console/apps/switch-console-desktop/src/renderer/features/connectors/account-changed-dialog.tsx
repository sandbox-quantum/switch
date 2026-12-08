import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { type ReactNode, useEffect, useState } from 'react';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { useCloseGuard } from '@renderer/lib/modal/use-close-guard';
import {
  type ConnectionAgent,
  type ConnectionCatalogEntry,
  githubThroughApp,
} from '@shared/core/switch-servers/connection-catalog';
import { useGitHubConnection, useReloadConnectors } from './connectors-queries';
import {
  type GitHubGrantChoice,
  connectedGitHub,
  emptyGitHubGrant,
  githubGrantResources,
} from './github-grant';
import { GitHubGrantPicker } from './github-grant-picker';
import { accountChangedIntro } from './grant-trouble';

/** One way out of a grant made for another account: what it does, and its button. */
function AccountChoice({
  title,
  detail,
  action,
}: {
  title: string;
  detail: string;
  action: ReactNode;
}) {
  return (
    <div className="flex items-center gap-3 px-3.5 py-3">
      <div className="min-w-0 flex-1">
        <p className="text-sm font-medium text-foreground">{title}</p>
        <p className="text-xs text-foreground-muted">{detail}</p>
      </div>
      {action}
    </div>
  );
}

/**
 * Fixing a grant made for another account than the one connected now: sign
 * in as that account again, which brings back every grant made as it, or
 * keep this account and grant it again (GitHub's by choosing its
 * repositories), or remove it. Nothing changes until one is picked.
 */
export function AccountChangedDialog({
  workspaceId,
  connection,
  agent,
  login,
  onReconnect,
  onClose,
}: {
  workspaceId: string;
  connection: ConnectionCatalogEntry;
  agent: ConnectionAgent;
  /** The account connected now; null where Switch doesn't say its name. */
  login: string | null;
  /** Sign in again, to choose the account the grant was made as. */
  onReconnect: () => void;
} & BaseModalProps) {
  const name = connection.name;
  const isGitHub = githubThroughApp(connection);
  const reload = useReloadConnectors(workspaceId);
  const github = useGitHubConnection(workspaceId, isGitHub);
  const reach = connectedGitHub(github.data);
  const [picking, setPicking] = useState(false);
  const [choice, setChoice] = useState<GitHubGrantChoice | null>(null);
  useEffect(() => {
    if (isGitHub && choice === null && github.data) setChoice(emptyGitHubGrant(github.data));
  }, [isGitHub, choice, github.data]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useCloseGuard(busy);
  const account = login ?? `the ${name} account connected now`;

  const run = async (work: () => Promise<unknown>, failure: string) => {
    setBusy(true);
    setError(null);
    try {
      await work();
      await reload();
      onClose();
    } catch (cause) {
      setError(failureText(cause, failure));
    } finally {
      setBusy(false);
    }
  };
  const grantAgain = (resources: Record<string, unknown>, access: 'read' | 'write' | null) =>
    run(
      () =>
        rpc.workspaces.setServiceGrant({
          workspaceId,
          agentId: agent.agent_id,
          service: connection.slug,
          access,
          resources,
        }),
      `Could not grant ${name} to ${agent.name} again.`
    );
  const remove = () =>
    run(
      () =>
        rpc.workspaces.removeServiceGrant({
          workspaceId,
          agentId: agent.agent_id,
          service: connection.slug,
        }),
      `Could not remove ${agent.name}'s ${name} access.`
    );
  const resources = choice ? githubGrantResources(choice) : null;

  return (
    <>
      <DialogHeader showCloseButton={!busy}>
        <DialogTitle>
          Fix {agent.name}&apos;s {name} access
        </DialogTitle>
      </DialogHeader>
      <DialogContentArea className="space-y-3 pt-0">
        <p className="text-sm text-foreground-muted" data-testid="account-changed-intro">
          {accountChangedIntro(agent.name, name, login)}
        </p>
        {picking && reach && choice ? (
          <div className="rounded-[10px] border border-border p-3.5">
            <GitHubGrantPicker
              github={reach}
              value={choice}
              readOnlyReason={connection.read_only_reason}
              label={`Repositories ${agent.name} can use`}
              onChange={setChoice}
            />
          </div>
        ) : (
          <div className="divide-y divide-border rounded-[10px] border border-border">
            <AccountChoice
              title="Reconnect as that account"
              detail={`${agent.name}'s grant works again, with any others made as that account.`}
              action={
                <Button
                  size="sm"
                  variant="outline"
                  disabled={busy}
                  onClick={() => {
                    onClose();
                    onReconnect();
                  }}
                >
                  Reconnect
                </Button>
              }
            />
            <AccountChoice
              title={`Keep ${account}`}
              detail={
                isGitHub
                  ? `Choose which of ${account}'s repositories ${agent.name} gets.`
                  : `${agent.name} gets ${name} as ${account}.`
              }
              action={
                isGitHub ? (
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={busy || reach === null}
                    onClick={() => setPicking(true)}
                  >
                    Choose repositories
                  </Button>
                ) : (
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={busy}
                    onClick={() =>
                      void grantAgain(
                        agent.grant?.resources ?? {},
                        connection.pass_through ? null : (agent.grant?.access ?? null)
                      )
                    }
                  >
                    {busy && <Spinner />}
                    Grant again
                  </Button>
                )
              }
            />
          </div>
        )}
        {isGitHub && github.isError && (
          <p role="alert" className="text-xs text-destructive">
            {failureText(github.error, 'Could not load your GitHub repositories.')}
          </p>
        )}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </DialogContentArea>
      <DialogFooter>
        {picking ? (
          <>
            <Button variant="outline" disabled={busy} onClick={() => setPicking(false)}>
              Back
            </Button>
            <Button
              disabled={busy || resources === null || choice === null}
              onClick={() => choice && resources && void grantAgain(resources, choice.access)}
            >
              {busy && <Spinner />}
              Grant {agent.name}
            </Button>
          </>
        ) : (
          <>
            <Button
              variant="ghost"
              className="mr-auto text-destructive"
              disabled={busy}
              onClick={() => void remove()}
            >
              Remove access
            </Button>
            <Button variant="outline" disabled={busy} onClick={onClose}>
              Cancel
            </Button>
          </>
        )}
      </DialogFooter>
    </>
  );
}
