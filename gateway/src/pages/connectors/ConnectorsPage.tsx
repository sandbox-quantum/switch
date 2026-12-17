import "@switch-console/chat-ui/theme.css";
import { ConnectorsCatalog } from "@switch-console/chat-ui/components/connectors-catalog";
import { LIST_PAGE_WIDTH } from "@switch-console/chat-ui/components/list-toolbar";
import { ServerPage } from "@switch-console/chat-ui/components/server-page";
import { AppInReviewNotice } from "@switch-console/chat-ui/components/connector-profile";
import { type ConnectorsHost, type ConnectorsTab } from "@switch-console/chat-ui/contracts/connectors";
import { failureText } from "@switch-console/chat-ui/model/failures";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { Alert, AlertAction, AlertDescription } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { SearchInput } from "@switch-console/chat-ui/primitives/search-input";
import { ArrowRight, Plus } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { matchesQuery } from "../../components/connectors/CatalogueGrid";
import ConfirmDialog from "../../components/ConfirmDialog";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import {
  type CatalogCategory,
  type ConnectLevel,
  type ServiceConnection,
  connectCustomConnector,
  fetchServiceConnectionsCatalog,
  fetchWorkspaceServices,
  setWorkspaceService,
} from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { CUSTOM_CONNECTORS } from "../../data/featureFlags";
import ConnectorIcon from "./ConnectorIcon";
import { cardViewer, catalogueMeta, connectWay, connectorCardView, isConnected, setUpPath } from "./connectorProfile";
import ConnectLevelDialog from "./ConnectLevelDialog";
import { connectLevels, listed } from "./levels";
import KeyDialog from "./KeyDialog";
import PasteDialog from "./PasteDialog";
import ConnectWayDialog from "./ConnectWayDialog";
import CustomConnectorDialog from "./CustomConnectorDialog";
import SignInChoicesDialog from "./SignInChoicesDialog";
import { useLeaveToSignIn } from "./signIn";

/** Where to ask for a service the catalogue does not list. */
const CONNECTOR_REQUEST_URL = "https://github.com/sandbox-quantum/switch/issues/new?template=connector_request.yml";

/** The tab's connectors, narrowed by the search: Yours holds what the person
 *  connected, working or not; Discover the whole catalogue. The ones that can
 *  be connected lead the ones not built yet, and custom ones lead those. */
function inTab(connections: ServiceConnection[], tab: ConnectorsTab, query: string): ServiceConnection[] {
  return connections
    .filter(
      (connection) =>
        listed(connection) && (tab === "discover" || isConnected(connection)) && matchesQuery(connection, query),
    )
    .sort((a, b) => Number(b.enabled) - Number(a.enabled) || Number(b.custom !== null) - Number(a.custom !== null));
}

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/**
 * Connectors, as Switch Console draws them: the services your agents can
 * reach in this workspace, and where you connect your own account to each.
 * It opens on Discover, the whole catalogue; Yours has what you connected. A
 * search covers both. A connector the workspace has off still shows, saying
 * so, and a workspace admin can turn it on from its card; Settings ›
 * Connectors has every switch. A workspace admin also sees how many people
 * here have connected each one.
 *
 * A card's plus connects where that can start here: a sign-in that returns
 * to this browser, first asking the level where there is one to pick, a key,
 * or a token pasted in place of a sign-in that only Switch Console can
 * finish. Everything else, and every connected card, opens the connector's
 * page, which explains.
 */
export default function ConnectorsPage() {
  const { session, capabilities } = useAuth();
  const navigate = useNavigate();
  const workspaceName = session?.tenant?.name ?? "this workspace";
  const admin = capabilities.administersWorkspace;
  const viewer = cardViewer(capabilities);

  const [connections, setConnections] = useState<ServiceConnection[] | null>(null);
  const [categories, setCategories] = useState<CatalogCategory[]>([]);
  const [people, setPeople] = useState<Map<string, number> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [peopleError, setPeopleError] = useState<string | null>(null);
  const [connectError, setConnectError] = useState<string | null>(null);
  const [tab, setTab] = useState<ConnectorsTab>("discover");
  const [query, setQuery] = useState("");
  const [keyFor, setKeyFor] = useState<ServiceConnection | null>(null);
  const [pasteFor, setPasteFor] = useState<ServiceConnection | null>(null);
  // Signing in through the server's app while the vendor still reviews it:
  // what its sign-in page will warn, said before leaving for it.
  const [reviewFor, setReviewFor] = useState<ServiceConnection | null>(null);
  const [choosingFor, setChoosingFor] = useState<ServiceConnection | null>(null);
  // How to sign in, for a vendor whose admin must approve Switch first.
  const [wayFor, setWayFor] = useState<ServiceConnection | null>(null);
  // Asking the level to connect at, and the level picked, by service.
  const [levelFor, setLevelFor] = useState<ServiceConnection | null>(null);
  const [picked, setPicked] = useState<{ slug: string; level: ConnectLevel } | null>(null);
  const levelOf = (slug: string): ConnectLevel | null => (picked?.slug === slug ? picked.level : null);
  const [turningOn, setTurningOn] = useState<ReadonlySet<string>>(new Set());
  const { leaving, leave } = useLeaveToSignIn();
  const [toast, setToast] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [addingCustom, setAddingCustom] = useState(false);

  const load = useCallback(async () => {
    try {
      const catalog = await fetchServiceConnectionsCatalog();
      setConnections(catalog.connections);
      setCategories(catalog.categories);
      setError(null);
    } catch (err) {
      setError(errorText(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  // The counts are an admin's extra, read apart from the catalogue: if they
  // can't be read, the catalogue still shows, and says the counts are missing.
  useEffect(() => {
    if (!admin) return;
    fetchWorkspaceServices().then(
      (data) => setPeople(new Map(data.services.map((s) => [s.slug, s.connected_members ?? 0]))),
      (err: unknown) => setPeopleError(errorText(err)),
    );
  }, [admin]);

  const find = (slug: string) => connections?.find((connection) => connection.slug === slug);

  // Where there is a level to pick, connecting asks it first.
  const connect = (connection: ServiceConnection): void => {
    setConnectError(null);
    if (connectLevels(connection).length > 1) {
      setLevelFor(connection);
      return;
    }
    void connectAt(connection, false, null);
  };

  // `reviewed`: the person has already been told the vendor will warn that
  // Switch's app is unverified, so it goes on to the sign-in. `level`: the
  // one picked, or null for the highest the service offers.
  const connectAt = (
    connection: ServiceConnection,
    reviewed: boolean,
    level: ConnectLevel | null,
  ): Promise<void> | undefined => {
    const way = connectWay(connection);
    if (way === "none") {
      return connectCustomConnector(connection.slug).then(
        () => {
          setToast(`Connected ${connection.name}.`);
          void load();
        },
        (err: unknown) => setConnectError(errorText(err)),
      );
    }
    if (way === "key") {
      setKeyFor(connection);
      return;
    }
    if (way === "paste") {
      setPasteFor(connection);
      return;
    }
    if (connection.app_in_review && !reviewed) {
      setReviewFor(connection);
      return;
    }
    if (connection.manual_sign_in || connection.web_allow_list) {
      setWayFor(connection);
      return;
    }
    if (connection.sign_in_choices?.length) {
      setChoosingFor(connection);
      return;
    }
    const going = leave(connection.slug, null, {}, level);
    if (reviewed) return going;
    going.catch((err: unknown) => setConnectError(errorText(err)));
  };

  const turnOn = async (connection: ServiceConnection) => {
    setTurningOn((now) => new Set(now).add(connection.slug));
    setConnectError(null);
    try {
      const { warning } = await setWorkspaceService(connection.slug, true);
      setToast(`${connection.name} is on in ${workspaceName}.`);
      setNotice(warning);
      await load();
    } catch (err) {
      setConnectError(failureText(err, `Couldn't turn ${connection.name} on in ${workspaceName}.`));
    } finally {
      setTurningOn((now) => {
        const next = new Set(now);
        next.delete(connection.slug);
        return next;
      });
    }
  };

  const host: ConnectorsHost = {
    Icon: ConnectorIcon,
    Search: SearchInput,
    open: (slug) => navigate(`/connectors/${slug}`),
    setUp: (slug) => navigate(setUpPath(find(slug)?.app?.slug ?? slug, viewer)),
    turnOn: (slug) => {
      const found = find(slug);
      if (found) void turnOn(found);
    },
    connect: (slug) => {
      const found = find(slug);
      if (found) connect(found);
    },
    requestConnector: () => window.open(CONNECTOR_REQUEST_URL, "_blank", "noopener,noreferrer"),
  };

  const cards = connections
    ? inTab(connections, tab, query).map((connection) =>
        connectorCardView(
          connection,
          viewer,
          // Custom connectors are not among the workspace services counted, so they show no count.
          catalogueMeta(connection, admin && connection.enabled && people ? (people.get(connection.slug) ?? null) : null),
          leaving === connection.slug || turningOn.has(connection.slug),
        ),
      )
    : undefined;
  const hasBetaInTab = connections
    ? inTab(connections, tab, "").some((connection) => connection.enabled && Boolean(connection.beta))
    : undefined;
  // From Yours, whether Discover lists anything for the search that Yours
  // does not.
  const more =
    tab === "yours" && (connections ?? []).some((c) => listed(c) && !isConnected(c) && matchesQuery(c, query));

  const dismissable = (variant: "destructive" | "info", text: ReactNode, onClose: () => void) => (
    <Alert variant={variant}>
      <AlertDescription>{text}</AlertDescription>
      <AlertAction>
        <Button size="sm" variant="ghost" onClick={onClose}>
          Dismiss
        </Button>
      </AlertAction>
    </Alert>
  );

  return (
    <div className={SHARED_UI_CLASS}>
      <ServerPage
        width={LIST_PAGE_WIDTH}
        title="Connectors"
        term="connector"
        description={`The services your agents can reach in ${workspaceName}. Connect your own account, then choose which of your agents may use it.`}
        action={
          <>
            {capabilities.features[CUSTOM_CONNECTORS] && (
              <Button size="sm" onClick={() => setAddingCustom(true)}>
                <Plus className="size-3.5" />
                Add custom connector
              </Button>
            )}
            {/* Turning a service on or off for everyone is in Settings; only
                the way there is here, for whoever may. */}
            {admin && (
              <Button variant="ghost" size="sm" onClick={() => navigate("/settings/connectors")}>
                Manage in Settings
                <ArrowRight className="size-3.5" />
              </Button>
            )}
          </>
        }
      >
        <ConnectorsCatalog
          cards={cards}
          categories={categories}
          hasBetaInTab={hasBetaInTab}
          notices={
            <>
              {error && connections !== null && (
                <Alert variant="warning">
                  <AlertDescription>
                    Couldn&apos;t refresh the connectors: {error}. These are the connectors as last loaded.
                  </AlertDescription>
                </Alert>
              )}
              {peopleError && (
                <Alert variant="warning">
                  <AlertDescription>
                    How many people have connected each one couldn&apos;t be read: {peopleError}
                  </AlertDescription>
                </Alert>
              )}
              {connectError && dismissable("destructive", connectError, () => setConnectError(null))}
              {notice && dismissable("info", notice, () => setNotice(null))}
            </>
          }
          failure={
            error &&
            connections === null && (
              <Alert variant="destructive">
                <AlertDescription>Couldn&apos;t load the connectors: {error}</AlertDescription>
                <AlertAction>
                  <Button size="sm" variant="outline" onClick={() => void load()}>
                    Retry
                  </Button>
                </AlertAction>
              </Alert>
            )
          }
          more={more}
          tab={tab}
          onTabChange={setTab}
          query={query}
          onQueryChange={setQuery}
          emptyCatalog="Switch offers no connectors yet."
          host={host}
        />
      </ServerPage>
      {keyFor && (
        <KeyDialog
          connection={keyFor}
          replacing={false}
          onClose={() => setKeyFor(null)}
          onSaved={(warning) => {
            setToast(`Connected ${keyFor.name}.`);
            setNotice(warning);
            setKeyFor(null);
            void load();
          }}
        />
      )}
      {levelFor && (
        <ConnectLevelDialog
          connection={levelFor}
          levels={connectLevels(levelFor)}
          agentsOn={[]}
          reconnecting={isConnected(levelFor)}
          onClose={() => setLevelFor(null)}
          onContinue={(level) => {
            setPicked({ slug: levelFor.slug, level });
            setLevelFor(null);
            connectAt(levelFor, false, level)?.catch((err: unknown) => setConnectError(errorText(err)));
          }}
        />
      )}
      {reviewFor && (
        <ConfirmDialog
          open
          title={`Connect ${reviewFor.name}`}
          description={
            <div className={SHARED_UI_CLASS}>
              <AppInReviewNotice vendor={reviewFor.publisher ?? reviewFor.name} />
            </div>
          }
          confirmLabel={`Continue to ${reviewFor.publisher ?? reviewFor.name}`}
          tone="plain"
          onConfirm={() => connectAt(reviewFor, true, levelOf(reviewFor.slug))}
          onClose={() => setReviewFor(null)}
        />
      )}
      {choosingFor && (
        <SignInChoicesDialog
          connection={choosingFor}
          onClose={() => setChoosingFor(null)}
          onContinue={(choices) => leave(choosingFor.slug, null, choices, levelOf(choosingFor.slug))}
        />
      )}
      {wayFor && (
        <ConnectWayDialog
          connection={wayFor}
          workspaceId={session?.tenant?.id ?? null}
          level={levelOf(wayFor.slug)}
          onClose={() => setWayFor(null)}
          onDirect={(choices) => leave(wayFor.slug, null, choices, levelOf(wayFor.slug))}
          onUseToken={
            wayFor.paste.length > 0
              ? () => {
                  setWayFor(null);
                  setPasteFor(wayFor);
                }
              : null
          }
          onConnected={() => {
            setToast(`${wayFor.name} is connected.`);
            setWayFor(null);
            void load();
          }}
        />
      )}
      {pasteFor && (
        <PasteDialog
          connection={pasteFor}
          replacing={false}
          onClose={() => setPasteFor(null)}
          onSaved={(warning) => {
            setToast(`Connected ${pasteFor.name}.`);
            setNotice(warning);
            setPasteFor(null);
            void load();
          }}
        />
      )}
      {addingCustom && (
        <CustomConnectorDialog
          admin={admin}
          workspaceName={workspaceName}
          categories={categories}
          onClose={() => setAddingCustom(false)}
          onAdded={(added) => {
            setAddingCustom(false);
            void load();
            // A key or no credentials connected it as it was added; a sign-in is next.
            if (added.auth_type === "oauth" && added.status === "not_connected") connect(added);
            else setToast(`Added ${added.name}.`);
          }}
        />
      )}
      <SuccessSnackbar message={toast} onClose={() => setToast(null)} />
    </div>
  );
}
