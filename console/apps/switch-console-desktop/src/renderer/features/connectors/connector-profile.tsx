import {
  ConnectorGeneral,
  ConnectorNotice,
  ConnectorProfileHeader,
  Fact,
} from '@switch-console/chat-ui/components/connector-profile';
import { FIX_LABEL } from '@switch-console/chat-ui/contracts/connectors';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { ExternalLink } from 'lucide-react';
import { useState } from 'react';
import { ConnectionIcon } from '@renderer/features/switch-servers/connection-icon';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { openExternalUrl } from '@renderer/lib/open-external';
import {
  type ConnectionCatalogEntry,
  githubThroughApp,
} from '@shared/core/switch-servers/connection-catalog';
import { pastedConnection } from './connect-flow';
import { ConnectorAgentsSection } from './connector-agents-section';
import { openConnectorAppSetUp } from './connector-app-set-up';
import { type ConnectorViewer, connectorCardState } from './connector-card-state';
import {
  connectedAsLine,
  isYours,
  profileConnectAction,
  signInLabel,
  tokenLifetimeLabel,
  workspaceOffNotice,
} from './connectors-catalog';
import { useReloadConnectors } from './connectors-queries';
import { GitHubReach } from './github-access-section';
import { offersAddAgent } from './grant-agents';
import { useConnectService } from './use-connect-service';

const ACTION_LABEL = {
  connect: 'Connect',
  reconnect: 'Reconnect',
  paste_again: 'Paste a new one',
  replace: 'Replace key',
} as const;

/**
 * One connector, in place of the catalog: who the person is connected as and
 * what they allowed, which of their agents use it, and the way to connect,
 * reconnect or disconnect. When the workspace has it off, a member is told
 * who can switch it on and an admin is offered the switch where it could
 * work; when its app is not set up, whoever may set it up is offered to, and
 * anyone else told who does. Opened right after connecting, the Add agent
 * search under the agents starts open.
 */
export function ConnectorProfile({
  serverId,
  workspaceId,
  connection,
  viewer,
  justConnected,
  onBack,
}: {
  serverId: string;
  workspaceId: string;
  connection: ConnectionCatalogEntry;
  viewer: ConnectorViewer;
  /** Set when the profile opens because the service was just connected, with the warning Switch gave. */
  justConnected: { warning: string | null } | null;
  onBack: () => void;
}) {
  const reload = useReloadConnectors(workspaceId);
  const { navigate } = useNavigate();
  const connect = useConnectService(serverId, workspaceId);
  const showDisconnect = useShowModal('disconnectServiceModal');
  const [enabling, setEnabling] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(justConnected !== null);
  const [notice, setNotice] = useState(justConnected?.warning ?? null);
  const afterConnected = (warning: string | null) => {
    if (!offersAddAgent(connection)) return;
    setNotice(warning);
    setAdding(true);
  };

  const state = connectorCardState(connection, viewer);
  const offNotice = workspaceOffNotice(connection, viewer.administers);
  // Whatever the server or workspace says, a connection the person has can be disconnected.
  const hasConnection = isYours(connection);
  const connectedAs = connectedAsLine(connection);
  const pasted = pastedConnection(connection);
  const action = profileConnectAction(connection);

  const enable = async () => {
    setEnabling(true);
    setError(null);
    try {
      await rpc.workspaces.setWorkspaceService({
        workspaceId,
        service: connection.slug,
        enabled: true,
      });
      await reload();
      if (!hasConnection && connection.connectable)
        connect({ ...connection, workspace_enabled: true }, 'connect', afterConnected);
    } catch (cause) {
      setError(failureText(cause, `Could not switch ${connection.name} on for the workspace.`));
    } finally {
      setEnabling(false);
    }
  };

  return (
    <div className="flex flex-col gap-8">
      <ConnectorProfileHeader
        Icon={ConnectionIcon}
        slug={connection.slug}
        name={connection.name}
        badge={
          state.kind !== 'connect' && state.kind !== 'connected'
            ? { label: state.label, tone: state.tone }
            : null
        }
        description={connection.description}
        back={{ label: 'Connectors', onBack }}
        actions={
          <>
            {state.fix === 'set_up' && (
              <Button
                onClick={() =>
                  openConnectorAppSetUp(serverId, connection.slug, viewer.appSetUp, navigate)
                }
              >
                {FIX_LABEL.set_up}
              </Button>
            )}
            {action && (
              <Button
                variant={connection.status === 'connected' ? 'outline' : 'default'}
                disabled={!connection.connectable}
                onClick={() => connect(connection, action, afterConnected)}
              >
                {action === 'connect' ? `Connect ${connection.name}` : ACTION_LABEL[action]}
              </Button>
            )}
            {hasConnection && (
              <Button variant="outline" onClick={() => showDisconnect({ workspaceId, connection })}>
                Disconnect
              </Button>
            )}
          </>
        }
      >
        {connectedAs && <p className="text-sm">{connectedAs}</p>}
        {connectedAs && pasted && connection.status === 'connected' && (
          <p className="text-sm text-foreground-muted">
            {pasted.reach} {pasted.lasts}.
          </p>
        )}
        {/* The workspace's own notice below says it, with the switch for whoever may. */}
        {state.detail && state.kind !== 'workspace_off' && (
          <p className="text-sm text-foreground-muted">{state.detail}</p>
        )}
      </ConnectorProfileHeader>

      {offNotice && (
        <ConnectorNotice
          action={
            offNotice.canEnable && (
              <Button size="sm" disabled={enabling} onClick={() => void enable()}>
                {enabling && <Spinner />}
                {hasConnection || !connection.connectable
                  ? 'Enable for the workspace'
                  : 'Enable for the workspace and connect'}
              </Button>
            )
          }
        >
          {offNotice.text}
        </ConnectorNotice>
      )}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}

      <ConnectorGeneral
        category={connection.category}
        facts={
          connection.unavailable_code === 'key_never_expires'
            ? []
            : [
                { label: 'Sign-in', value: signInLabel(connection) },
                { label: 'Agent access lasts', value: tokenLifetimeLabel(connection) },
              ]
        }
        note={connection.agent_access_note}
        more={
          <>
            <MoreAbout connection={connection} />
            {githubThroughApp(connection) && state.kind === 'connected' && (
              <GitHubReach serverId={serverId} workspaceId={workspaceId} />
            )}
          </>
        }
      />

      <ConnectorAgentsSection
        serverId={serverId}
        workspaceId={workspaceId}
        connection={connection}
        connected={state.kind === 'connected'}
        adding={adding}
        onAddingChange={setAdding}
        notice={notice}
      />
    </div>
  );
}

/** A vendor's own page, opened in the browser. */
function OutLink({ href, label }: { href: string; label: string }) {
  return (
    <button
      type="button"
      className="inline-flex items-center gap-1 text-foreground underline underline-offset-2"
      onClick={() => void openExternalUrl(href, `Could not open ${label.toLowerCase()}`)}
    >
      {label}
      <ExternalLink className="size-3.5" />
    </button>
  );
}

/** Who makes it and its own pages, under its facts. */
function MoreAbout({ connection }: { connection: ConnectionCatalogEntry }) {
  if (!connection.publisher && !connection.links) return null;
  return (
    <div className="grid grid-cols-3 gap-6 border-t border-border pt-4">
      {connection.publisher && <Fact label="Made by">{connection.publisher}</Fact>}
      {connection.links && (
        <div className="col-span-2">
          <Fact label="More info">
            <span className="flex flex-wrap gap-4">
              <OutLink href={connection.links.documentation} label="Documentation" />
              <OutLink href={connection.links.support} label="Support" />
              <OutLink href={connection.links.privacy} label="Privacy policy" />
            </span>
          </Fact>
        </div>
      )}
    </div>
  );
}
