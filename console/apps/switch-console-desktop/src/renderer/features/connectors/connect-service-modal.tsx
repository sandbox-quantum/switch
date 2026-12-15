import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { useState } from 'react';
import { pasteAgainMethod } from '@renderer/features/connectors/connect-flow';
import { GitHubTokenStep } from '@renderer/features/switch-servers/github-token-step';
import { ManagedGitHubStep } from '@renderer/features/switch-servers/managed-github-step';
import { workspaceServiceCalls } from '@renderer/features/switch-servers/service-calls';
import { ServiceConnectStep } from '@renderer/features/switch-servers/service-connect-step';
import { ServiceKeyStep } from '@renderer/features/switch-servers/service-key-step';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { useCloseGuard } from '@renderer/lib/modal/use-close-guard';
import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';
import { useConnectionAgents } from './connectors-queries';
import { offersAddAgent } from './grant-agents';

/** Where the connect dialog opens: see `ConnectServiceModal`. */
export type ConnectStart = 'connect' | 'reconnect' | 'replace' | 'paste_again';

/**
 * Connecting one service from its Connectors profile: GitHub's own step, a key
 * form, or the generic sign-in, as the catalog entry calls for. A service the
 * person then adds agents to from its page closes the dialog as soon as it is
 * connected, so the page, with its Add agent search open, is what they see
 * next. GitHub's stays open once connected, showing the repositories reached,
 * until Done; the page behind is already current. `startAt: 'replace'` opens
 * on the form that replaces a connected key, which keeps every agent's access;
 * `'reconnect'` opens on a new sign-in, even while one is connected;
 * `'paste_again'` on the paste step, to paste a new token or keys in place of
 * ones the vendor refused, the way they were pasted.
 */
export function ConnectServiceModal({
  serverId,
  workspaceId,
  connection,
  startAt,
  onConnected,
  onClose,
}: {
  serverId: string;
  workspaceId: string;
  connection: ConnectionCatalogEntry;
  startAt: ConnectStart;
  /** Runs as soon as the service is connected, with the warning Switch gave. */
  onConnected: (warning: string | null) => void;
} & BaseModalProps) {
  const calls = workspaceServiceCalls(workspaceId);
  // Named where moving the connection to Read and write lets them write too.
  const agents = useConnectionAgents(workspaceId, connection.slug);
  const agentsOn = (agents.data ?? []).filter((agent) => agent.granted).map((agent) => agent.name);
  const githubToken =
    connection.slug === 'github'
      ? (connection.paste.find((way) => way.method === 'token') ?? null)
      : null;
  const [pastingToken, setPastingToken] = useState(
    githubToken !== null && startAt === 'paste_again'
  );
  const connected = (warning: string | null) => {
    onConnected(warning);
    if (offersAddAgent(connection)) onClose();
  };

  if (startAt === 'replace' && connection.key)
    return (
      <ServiceKeyStep
        calls={calls}
        connection={connection}
        form={connection.key}
        replacing
        onBack={onClose}
        onConnected={onConnected}
      />
    );
  if (githubToken !== null && pastingToken)
    return (
      <GitHubTokenStep
        calls={calls}
        connection={connection}
        method={githubToken}
        onBack={() => setPastingToken(false)}
        onConnected={(warning) => {
          setPastingToken(false);
          onConnected(warning);
        }}
      />
    );
  if (connection.slug === 'github')
    return (
      <ManagedGitHubStep
        serverId={serverId}
        onBack={onClose}
        onDone={onClose}
        onConnected={onConnected}
        onUseToken={githubToken === null ? undefined : () => setPastingToken(true)}
        appUnavailable={connection.sign_in_unavailable_reason}
      />
    );
  if (connection.auth_type === 'none')
    return (
      <NoCredentialsStep
        workspaceId={workspaceId}
        connection={connection}
        onBack={onClose}
        onConnected={connected}
      />
    );
  if (connection.key)
    return (
      <ServiceKeyStep
        calls={calls}
        connection={connection}
        form={connection.key}
        replacing={false}
        onBack={onClose}
        onConnected={connected}
      />
    );
  return (
    <ServiceConnectStep
      calls={calls}
      connection={connection}
      levels={connection.connect_levels}
      reconnecting={startAt === 'reconnect'}
      agentsOn={agentsOn}
      startOn={startAt === 'paste_again' ? pasteAgainMethod(connection) : null}
      onBack={onClose}
      onConnected={connected}
    />
  );
}

/** Connecting a custom connector to a server that asks for no credentials: one confirmation. */
function NoCredentialsStep({
  workspaceId,
  connection,
  onBack,
  onConnected,
}: {
  workspaceId: string;
  connection: ConnectionCatalogEntry;
  onBack: () => void;
  onConnected: (warning: string | null) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useCloseGuard(busy);
  const connect = async () => {
    setBusy(true);
    setError(null);
    try {
      await rpc.workspaces.connectCustomConnector({ workspaceId, service: connection.slug });
      onConnected(null);
    } catch (cause) {
      setError(failureText(cause, `Could not connect ${connection.name}.`));
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <DialogHeader showCloseButton={!busy}>
        <DialogTitle>Connect {connection.name}</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="space-y-4 pt-0">
        <p className="text-sm text-foreground-muted">
          {connection.name} needs no sign-in: Switch connects to it without credentials.
        </p>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onBack} disabled={busy}>
          Back
        </Button>
        <Button disabled={busy || !connection.connectable} onClick={() => void connect()}>
          Connect {connection.name}
        </Button>
      </DialogFooter>
    </>
  );
}
