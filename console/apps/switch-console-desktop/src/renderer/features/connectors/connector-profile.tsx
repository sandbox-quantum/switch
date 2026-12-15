import {
  ConnectorGeneral,
  ConnectorNotice,
  ConnectorProfileHeader,
  Fact,
} from '@switch-console/chat-ui/components/connector-profile';
import { CustomConnectorTools } from '@switch-console/chat-ui/components/custom-connector-form';
import {
  type CatalogCategory,
  FIX_LABEL,
  audienceLabel,
  customSignInLabel,
} from '@switch-console/chat-ui/contracts/connectors';
import { Alert, AlertDescription, AlertTitle } from '@switch-console/chat-ui/primitives/alert';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { CirclePause, ExternalLink, Replace, TriangleAlert } from 'lucide-react';
import { useCallback, useState } from 'react';
import { ConnectionIcon } from '@renderer/features/switch-servers/connection-icon';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { DescribedFailure } from '@renderer/lib/errors/describe-failure';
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
import {
  type ConnectorViewer,
  connectorCardState,
  connectorCardView,
} from './connector-card-state';
import {
  connectedAsLine,
  isYours,
  profileConnectAction,
  signInLabel,
  tokenLifetimeLabel,
  workspaceOffNotice,
} from './connectors-catalog';
import { useConnectionAgents, useReloadConnectors } from './connectors-queries';
import { GitHubReach } from './github-access-section';
import { offersAddAgent } from './grant-agents';
import { replacedAppNotice } from './grant-trouble';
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
  categories,
  replacements,
  onOpen,
  viewer,
  justConnected,
  back,
}: {
  serverId: string;
  workspaceId: string;
  connection: ConnectionCatalogEntry;
  /** Ordered browse taxonomy from `GET /service-connections`; passed to custom-connector edits. */
  categories?: readonly CatalogCategory[];
  /** The connectors that replace this one (`replaced_by`), as the catalog lists them. */
  replacements: Pick<ConnectionCatalogEntry, 'slug' | 'name'>[];
  /** Opens another connector's profile. */
  onOpen: (slug: string) => void;
  viewer: ConnectorViewer;
  /** Set when the profile opens because the service was just connected, with the warning Switch gave. */
  justConnected: { warning: string | null } | null;
  /** Where the back button goes, and the page it names. */
  back: { label: string; onBack: () => void };
}) {
  const reload = useReloadConnectors(workspaceId);
  const { navigate } = useNavigate();
  const connect = useConnectService(serverId, workspaceId);
  const showDisconnect = useShowModal('disconnectServiceModal');
  const showEdit = useShowModal('editCustomConnectorModal');
  const showRemove = useShowModal('removeCustomConnectorModal');
  const listTools = useCallback(
    async (service: string) => {
      try {
        return await rpc.workspaces.getCustomConnectorTools({ workspaceId, service });
      } catch (cause) {
        throw new DescribedFailure(cause, 'Switch could not reach the connector.');
      }
    },
    [workspaceId]
  );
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
  const card = connectorCardView(connection, viewer, false);
  const { custom } = connection;
  const offNotice = workspaceOffNotice(connection, viewer.administers);
  // Whatever the server or workspace says, a connection the person has can be disconnected.
  const hasConnection = isYours(connection);
  // Other connectors take its place: it isn't connected anew.
  const superseded = connection.replaced_by.length > 0;
  const connectedAs = connectedAsLine(connection);
  const pasted = pastedConnection(connection);
  const action = profileConnectAction(connection);
  const github = connection.slug === 'github';
  const agents = useConnectionAgents(workspaceId, connection.slug);
  const granted = agents.data?.filter((agent) => agent.granted) ?? [];
  const replaced = replacedAppNotice(connection, granted.length);
  // GitHub, working, may move between its App and a pasted token in place:
  // its agents' App grants are kept either way, giving no access while it is
  // on a token. Every other service's grants go with such a switch, so it is
  // not offered there.
  const switchesWay =
    github &&
    connection.status === 'connected' &&
    connection.connectable &&
    connection.paste.some((offered) => offered.method === 'token');
  const onToken = github && connection.method === 'token';
  const paused =
    onToken &&
    connection.status === 'connected' &&
    granted.some((agent) => agent.grant?.reach !== null && agent.grant?.reach !== undefined);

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

  // As its card says it: replaced, or else limited where it can be used.
  const replacedBy = connection.replaced_by.length > 0;
  const usable = state.kind === 'connect' || state.kind === 'connected';
  const limit = usable && !replacedBy ? connection.access_limit : null;

  return (
    <div className="flex flex-col gap-8">
      <ConnectorProfileHeader
        Icon={ConnectionIcon}
        slug={connection.slug}
        name={connection.name}
        iconUrl={card.iconUrl}
        beta={Boolean(connection.beta)}
        badge={card.badge}
        tags={card.tags}
        description={card.description}
        back={back}
        actions={
          <>
            {state.fix === 'set_up' && (
              <Button
                onClick={() =>
                  openConnectorAppSetUp(
                    serverId,
                    connection.app?.slug ?? connection.slug,
                    viewer.appSetUp,
                    navigate
                  )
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
            {switchesWay && !onToken && (
              <Button variant="ghost" onClick={() => connect(connection, 'paste_again', () => {})}>
                Use a token instead
              </Button>
            )}
            {switchesWay && onToken && connection.sign_in_unavailable_reason === null && (
              <Button variant="ghost" onClick={() => connect(connection, 'reconnect', () => {})}>
                Sign in with the GitHub App instead
              </Button>
            )}
            {hasConnection && (
              <Button variant="outline" onClick={() => showDisconnect({ workspaceId, connection })}>
                Disconnect
              </Button>
            )}
            {custom?.can_edit && (
              <>
                <Button
                  variant="outline"
                  onClick={() =>
                    showEdit({ workspaceId, connection: { ...connection, custom }, categories })
                  }
                >
                  Edit
                </Button>
                <Button
                  variant="outline"
                  onClick={() => showRemove({ workspaceId, connection, onSuccess: back.onBack })}
                >
                  Remove
                </Button>
              </>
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
        {/* A replaced connector can't be reconnected; its notice below says so. */}
        {state.detail &&
          state.kind !== 'workspace_off' &&
          !(superseded && state.kind === 'reconnect') && (
            <p className="text-sm text-foreground-muted">{state.detail}</p>
          )}
        {limit !== null && <p className="text-sm text-foreground-muted">{limit}</p>}
      </ConnectorProfileHeader>

      {superseded && (
        <Alert
          className="border-border *:[svg]:text-foreground-muted"
          data-testid="replaced-by-notice"
        >
          <Replace aria-hidden />
          <AlertTitle>{connection.name} is now separate connectors</AlertTitle>
          <AlertDescription>
            <p>
              Connect{' '}
              {replacements.map((entry, index) => (
                <span key={entry.slug}>
                  {index > 0 && (index === replacements.length - 1 ? ' and ' : ', ')}
                  <button type="button" className="underline" onClick={() => onOpen(entry.slug)}>
                    {entry.name}
                  </button>
                </span>
              ))}{' '}
              instead, each for reading or for reading and writing.
              {state.kind === 'connected' &&
                ` Your ${connection.name} sign-in keeps working until you disconnect it.`}
              {state.kind === 'reconnect' &&
                ` Your ${connection.name} sign-in stopped working, and it can't be reconnected.`}
            </p>
          </AlertDescription>
        </Alert>
      )}

      {replaced && (
        <Alert
          className="border-border *:[svg]:text-foreground-warning"
          data-testid="replaced-app-notice"
        >
          <TriangleAlert aria-hidden />
          <AlertTitle>{replaced.title}</AlertTitle>
          <AlertDescription>{replaced.description}</AlertDescription>
        </Alert>
      )}
      {paused && (
        <Alert
          className="border-border *:[svg]:text-foreground-muted"
          data-testid="grants-paused-notice"
        >
          <CirclePause aria-hidden />
          <AlertTitle>Repository grants are paused while GitHub is on a token</AlertTitle>
          <AlertDescription>
            Sign in with the GitHub App to resume them. Nothing needs granting again.
          </AlertDescription>
        </Alert>
      )}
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
        categories={connection.categories}
        facts={
          custom
            ? [
                { label: 'Sign-in', value: customSignInLabel(connection.auth_type, custom) },
                { label: 'Who can use it', value: audienceLabel(custom, 'this workspace') },
              ]
            : connection.unavailable_code === 'key_never_expires'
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

      {custom && (
        <CustomConnectorTools
          slug={connection.slug}
          name={connection.name}
          connected={connection.status === 'connected'}
          listTools={listTools}
        />
      )}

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

const LINK_LABELS = {
  documentation: 'Documentation',
  support: 'Support',
  privacy: 'Privacy policy',
} as const;

/** Who makes it, who added a custom one, its own pages and a custom one's address, under its facts. */
function MoreAbout({ connection }: { connection: ConnectionCatalogEntry }) {
  const { custom } = connection;
  const links = (Object.keys(LINK_LABELS) as (keyof typeof LINK_LABELS)[]).flatMap((field) => {
    const href = connection.links?.[field];
    return href ? [{ href, label: LINK_LABELS[field] }] : [];
  });
  if (!connection.publisher && links.length === 0 && !custom) return null;
  return (
    <div className="grid grid-cols-1 gap-6 border-t border-border pt-4 sm:grid-cols-3">
      {connection.publisher && <Fact label="Made by">{connection.publisher}</Fact>}
      {custom && (
        <Fact label="Added by">
          {custom.added_by.name} · {new Date(custom.added_at).toLocaleDateString()}
        </Fact>
      )}
      {links.length > 0 && (
        <div className={custom ? undefined : 'col-span-2'}>
          <Fact label="More info">
            <span className="flex flex-wrap gap-4">
              {links.map((link) => (
                <OutLink key={link.label} {...link} />
              ))}
            </span>
          </Fact>
        </div>
      )}
      {custom && (
        <div className="col-span-3">
          <Fact label="Connector URL">
            <p className="font-mono text-xs break-all text-foreground-muted">{custom.url}</p>
          </Fact>
        </div>
      )}
    </div>
  );
}
