import { ConnectorsCatalog } from '@switch-console/chat-ui/components/connectors-catalog';
import { LIST_PAGE_WIDTH } from '@switch-console/chat-ui/components/list-toolbar';
import { ServerPage } from '@switch-console/chat-ui/components/server-page';
import type { ConnectorsHost, ConnectorsTab } from '@switch-console/chat-ui/contracts/connectors';
import { Alert, AlertAction, AlertDescription } from '@switch-console/chat-ui/primitives/alert';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { ArrowRight, Plug, Plus } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { useEffect, useState } from 'react';
import type { GuardResult, ViewDefinition, ViewId } from '@renderer/app/view-registry';
import { ConnectionIcon } from '@renderer/features/switch-servers/connection-icon';
import { homeRedirect } from '@renderer/features/switch-servers/home-target';
import { servesWebGateway } from '@renderer/features/switch-servers/server-gateway';
import { ServerSectionTitlebar } from '@renderer/features/switch-servers/server-section-titlebar';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import {
  administersWorkspaceInScope,
  operatesServer,
} from '@renderer/features/switch-servers/workspace-admin';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate, useParams } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { openExternalUrl } from '@renderer/lib/open-external';
import { appState } from '@renderer/lib/stores/app-state';
import { SearchInput } from '@renderer/lib/ui/search-input';
import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';
import { runsOnThisComputer } from '@shared/core/switch-servers/switch-servers';
import { openConnectorAppSetUp } from './connector-app-set-up';
import { type ConnectorViewer, connectorAppSetUp, connectorCardView } from './connector-card-state';
import { ConnectorProfile } from './connector-profile';
import {
  CONNECTOR_REQUEST_URL,
  connectorsInTab,
  connectorsPageAccess,
  moreOnDiscover,
} from './connectors-catalog';
import {
  useConnectorAppManagement,
  useConnectorCatalogWithTaxonomy,
  useReloadConnectors,
  useServerFeatureFlags,
} from './connectors-queries';
import { FlagsUnreadable } from './flags-unreadable';
import { offersAddAgent } from './grant-agents';
import { useConnectService } from './use-connect-service';

function useServerId(): string {
  return useParams('connectors').params.serverId;
}

const ConnectorsTitlebar = observer(function ConnectorsTitlebar() {
  return <ServerSectionTitlebar serverId={useServerId()} icon={Plug} label="Connectors" />;
});

const DESCRIPTION = 'Connect external services for your agents. Connectors are enabled per agent.';

/**
 * The connector catalog of the workspace in scope on the server. Behind the
 * server's `service_connections` flag: with it off there is no page, and
 * reaching it anyway goes to Your Agents rather than drawing an empty one.
 * Flags that could never be read are said to be, not taken as off.
 */
const ConnectorsPanel = observer(function ConnectorsPanel() {
  const serverId = useServerId();
  const { navigate } = useNavigate();
  const flags = useServerFeatureFlags(serverId);
  const access = connectorsPageAccess(flags);
  const workspaceId = workspacesStore.idOnServerInScope(serverId);
  const server = switchServersStore.servers.find((s) => s.id === serverId);
  const person: Person = {
    operator: operatesServer(serverId),
    administers: administersWorkspaceInScope(serverId),
    onThisComputer: server !== undefined && runsOnThisComputer(server),
  };
  const servesDashboard = server !== undefined && servesWebGateway(server);
  useEffect(() => {
    if (access === 'absent') navigate('serverAgents', { serverId });
  }, [access, navigate, serverId]);

  if (access === 'unreadable')
    return (
      <ServerPage
        width={LIST_PAGE_WIDTH}
        title="Connectors"
        term="connector"
        description={DESCRIPTION}
      >
        <FlagsUnreadable flags={flags} />
      </ServerPage>
    );
  if (access !== 'shown' || workspaceId === null)
    return (
      <ServerPage
        width={LIST_PAGE_WIDTH}
        title="Connectors"
        term="connector"
        description={DESCRIPTION}
      >
        <Spinner />
      </ServerPage>
    );
  // Keyed so a workspace switch starts from the catalog, not another workspace's profile.
  return (
    <Connectors
      key={workspaceId}
      serverId={serverId}
      workspaceId={workspaceId}
      person={person}
      servesDashboard={servesDashboard}
      customConnectors={flags?.flags.custom_connectors === true}
    />
  );
});

/** Who is looking, short of who sets up the server's connector apps, which the server may answer. */
type Person = Omit<ConnectorViewer, 'appSetUp'>;

/**
 * The catalog, or one connector's profile in front of it. Which is open is a
 * view param, so the sidebar's Connectors entry and the history arrows move
 * between the two as they do between a room and Your Rooms. Whether the
 * profile opened because the service was just connected is this page's own
 * business, kept here and dropped as soon as the person moves on.
 *
 * Where the server serves the dashboard, it is asked who
 * sets up its connector apps, and the catalog waits for the answer rather
 * than offering Set up to the wrong people meanwhile. An answer that cannot
 * be read leaves Set up to the operator alone, as on a server that does not
 * say, and the page says so wherever an app is waiting to be set up.
 */
function Connectors({
  serverId,
  workspaceId,
  person,
  servesDashboard,
  customConnectors,
}: {
  serverId: string;
  workspaceId: string;
  person: Person;
  /** The server serves the web dashboard, where its connector apps are set up. */
  servesDashboard: boolean;
  /** The server's `custom_connectors` flag: whether people may add their own. */
  customConnectors: boolean;
}) {
  const catalog = useConnectorCatalogWithTaxonomy(workspaceId);
  const management = useConnectorAppManagement(workspaceId, servesDashboard);
  // A refetch that failed keeps the last answer in `data`; the page says it
  // couldn't check, so it goes by none.
  const answer = management.isError ? undefined : management.data;
  const viewer: ConnectorViewer = {
    ...person,
    appSetUp: connectorAppSetUp({
      operator: person.operator,
      servesDashboard,
      canManage: answer?.canManage ?? null,
      inDashboard: answer?.inDashboard ?? null,
    }),
  };
  const entries = management.isLoading ? undefined : catalog.data?.connections;
  const categories = catalog.data?.categories;
  const setUpUnchecked = management.isError ? (
    <AppSetUpUnchecked error={management.error} onRetry={() => void management.refetch()} />
  ) : null;
  const [tab, setTab] = useState<ConnectorsTab>('discover');
  const [query, setQuery] = useState('');
  const { navigate } = useNavigate();
  const { connector: open = null, back: backTo = null } = useParams('connectors').params;
  const [justConnected, setJustConnected] = useState<{
    slug: string;
    warning: string | null;
  } | null>(null);
  useEffect(() => {
    if (justConnected && justConnected.slug !== open) setJustConnected(null);
  }, [open, justConnected]);
  const openProfile = (slug: string) => navigate('connectors', { serverId, connector: slug });
  const connect = useConnectService(serverId, workspaceId);
  const reload = useReloadConnectors(workspaceId);
  const showAddCustom = useShowModal('addCustomConnectorModal');
  // A key or no credentials connected it as it was added; a sign-in is next.
  const addCustom = () =>
    showAddCustom({
      workspaceId,
      admin: viewer.administers,
      categories,
      onSuccess: (added) => {
        openProfile(added.slug);
        if (added.auth_type === 'oauth' && added.status === 'not_connected')
          connect(added, 'connect', (warning) => setJustConnected({ slug: added.slug, warning }));
        else setJustConnected({ slug: added.slug, warning: null });
      },
    });
  const [turningOn, setTurningOn] = useState<ReadonlySet<string>>(new Set());
  const turnOn = async (entry: ConnectionCatalogEntry) => {
    setTurningOn((now) => new Set(now).add(entry.slug));
    try {
      await rpc.workspaces.setWorkspaceService({
        workspaceId,
        service: entry.slug,
        enabled: true,
      });
      await reload();
    } catch (cause) {
      toast({
        title: failureText(cause, `Could not turn ${entry.name} on for the workspace.`),
        variant: 'destructive',
      });
    } finally {
      setTurningOn((now) => {
        const next = new Set(now);
        next.delete(entry.slug);
        return next;
      });
    }
  };

  const entry = (slug: string) => entries?.find((each) => each.slug === slug);
  const host: ConnectorsHost = {
    Icon: ConnectionIcon,
    Search: SearchInput,
    open: openProfile,
    setUp: (slug) =>
      openConnectorAppSetUp(serverId, entry(slug)?.app?.slug ?? slug, viewer.appSetUp, navigate),
    turnOn: (slug) => {
      const found = entry(slug);
      if (found) void turnOn(found);
    },
    connect: (slug) => {
      const found = entry(slug);
      if (!found) return;
      connect(found, 'connect', (warning) => {
        if (!offersAddAgent(found)) return;
        openProfile(found.slug);
        setJustConnected({ slug: found.slug, warning });
      });
    },
    requestConnector: () =>
      void openExternalUrl(CONNECTOR_REQUEST_URL, 'Could not open the connector request form'),
  };

  const opened = open === null ? null : entries?.find((entry) => entry.slug === open);
  // The profile replaces the whole page, title included: it is a place of its
  // own, reached from the catalog, with the way back at its top. Same column
  // as `ServerPage`, so moving between the two does not shift the content.
  // A failed re-read keeps the last data, so the profile says so rather than
  // showing what may no longer be true as if it were.
  if (opened)
    return (
      <div className="relative z-10 flex min-h-0 flex-1 flex-col bg-background">
        <div className="flex min-h-0 flex-1 flex-col overflow-auto">
          <div className="mx-auto w-full space-y-4 px-10 py-8" style={{ maxWidth: 880 }}>
            {catalog.isError && (
              <CatalogError error={catalog.error} onRetry={() => void catalog.refetch()} />
            )}
            {opened.unavailable_code === 'app_not_set_up' && setUpUnchecked}
            <ConnectorProfile
              key={opened.slug}
              serverId={serverId}
              workspaceId={workspaceId}
              connection={opened}
              categories={categories}
              replacements={(entries ?? []).filter((entry) =>
                opened.replaced_by.includes(entry.slug)
              )}
              onOpen={openProfile}
              viewer={viewer}
              justConnected={
                justConnected?.slug === opened.slug ? { warning: justConnected.warning } : null
              }
              back={{
                label: backTo?.label ?? 'Connectors',
                onBack: () =>
                  backTo === null
                    ? navigate('connectors', { serverId })
                    : appState.navigation.navigate(backTo.view),
              }}
            />
          </div>
        </div>
      </div>
    );

  return (
    <ServerPage
      width={LIST_PAGE_WIDTH}
      title="Connectors"
      term="connector"
      description={DESCRIPTION}
      action={
        <>
          {customConnectors && (
            <Button size="sm" onClick={addCustom}>
              <Plus className="size-3.5" />
              Add custom connector
            </Button>
          )}
          {/* Turning a service on or off for everyone is in Settings; only the
              way there is here, for whoever may. */}
          {viewer.administers && (
            <Button
              variant="ghost"
              size="sm"
              onClick={() => navigate('settings', { tab: 'connectors' })}
            >
              Manage in Settings
              <ArrowRight className="size-3.5" />
            </Button>
          )}
        </>
      }
    >
      <ConnectorsCatalog
        categories={categories}
        notices={
          entries?.some((entry) => entry.unavailable_code === 'app_not_set_up') && setUpUnchecked
        }
        cards={
          entries &&
          connectorsInTab(entries, tab, query).map((each) =>
            connectorCardView(each, viewer, turningOn.has(each.slug))
          )
        }
        hasBetaInTab={entries?.some(
          (each) =>
            connectorsInTab(entries, tab, '').includes(each) && each.enabled && Boolean(each.beta)
        )}
        failure={
          catalog.isError ? (
            <CatalogError error={catalog.error} onRetry={() => void catalog.refetch()} />
          ) : null
        }
        more={entries !== undefined && tab === 'yours' && moreOnDiscover(entries, query)}
        tab={tab}
        onTabChange={setTab}
        query={query}
        onQueryChange={setQuery}
        emptyCatalog="This server offers no connectors."
        host={host}
      />
    </ServerPage>
  );
}

/**
 * The server could not be asked who may set up its connector apps, so Set up
 * is the operator's alone, as on a server that does not say.
 */
function AppSetUpUnchecked({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  return (
    <Alert variant="warning">
      <AlertDescription>
        {`Couldn't check who can set up connector apps on this server, so only whoever runs it is offered Set up. ${failureText(error, 'Reading your session on the server failed.')}`}
      </AlertDescription>
      <AlertAction>
        <Button size="sm" variant="outline" onClick={onRetry}>
          Retry
        </Button>
      </AlertAction>
    </Alert>
  );
}

function CatalogError({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  return (
    <Alert variant="destructive">
      <AlertDescription>{failureText(error, 'Could not load the connectors.')}</AlertDescription>
      <AlertAction>
        <Button size="sm" variant="outline" onClick={onRetry}>
          Retry
        </Button>
      </AlertAction>
    </Alert>
  );
}

/** Where a connector's back button goes when another page opened it. */
export type ConnectorBack = { label: string; view: ViewId };

export const connectorsView = {
  WrapView: ({
    children,
  }: {
    children: React.ReactNode;
    serverId: string;
    /** The connector whose profile is open in front of the catalog. */
    connector?: string;
    /** The page that opened the profile: its name on the back button, and its view, which back returns to as last shown. */
    back?: ConnectorBack;
  }) => <>{children}</>,
  TitlebarSlot: ConnectorsTitlebar,
  MainPanel: ConnectorsPanel,
  canActivate: (params: unknown): GuardResult => {
    const serverId =
      typeof params === 'object' && params !== null
        ? (params as { serverId?: unknown }).serverId
        : undefined;
    if (typeof serverId !== 'string') return homeRedirect();
    return { ok: true };
  },
} satisfies ViewDefinition<{ serverId: string; connector?: string; back?: ConnectorBack }>;
