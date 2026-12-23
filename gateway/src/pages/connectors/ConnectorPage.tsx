import "@switch-console/chat-ui/theme.css";
import { CircularProgress, Dialog, DialogActions, DialogContent, DialogContentText, DialogTitle } from "@mui/material";
import {
  ConnectorGeneral,
  ConnectorNotice,
  AppInReviewNotice,
  ConnectorProfileHeader,
  Fact,
} from "@switch-console/chat-ui/components/connector-profile";
import { ConnectorReach, reachSummary } from "@switch-console/chat-ui/components/github-repositories";
import { CustomConnectorTools } from "@switch-console/chat-ui/components/custom-connector-form";
import { FIX_LABEL, audienceLabel } from "@switch-console/chat-ui/contracts/connectors";
import { LINK_LABEL } from "@switch-console/chat-ui/model/custom-connectors";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { Alert, AlertAction, AlertDescription, AlertTitle } from "@switch-console/chat-ui/primitives/alert";
import type { ConnectLevel } from "@switch-console/chat-ui/components/connect-level-choice";
import { Badge } from "@switch-console/chat-ui/primitives/badge";
import { Button, buttonVariants } from "@switch-console/chat-ui/primitives/button";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { ArrowLeft, CirclePause, Eye, ExternalLink, Pencil, Replace, ShieldAlert, TriangleAlert } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { Link as RouterLink, useLocation, useNavigate, useParams, useSearchParams } from "react-router";
import ConfirmDialog from "../../components/ConfirmDialog";
import LinkedText from "../../components/LinkedText";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import type {
  ConnectedPerson,
  GitHubAppUsed,
  GitHubConnection,
  ServiceAgent,
  ServiceConnection,
  ServiceInWorkspace,
} from "@switch-console/switch-client/contracts/connectors";
import { connectorsClient } from "../../data/clients";
import { agentDirectory } from "../../data/clients";
import { ApiError } from "../../data/gatewayCall";
import { useAuth } from "../../data/AuthContext";
import { connectLevels } from "./levels";
import { formatDate } from "../../theme/format";
import UserAvatar from "../workspace/UserAvatar";
import { AllowListAfterFailure } from "./AllowListSteps";
import ConnectLevelDialog from "./ConnectLevelDialog";
import ConnectWayDialog, { pendingManualSignIn } from "./ConnectWayDialog";
import ConnectChoices, { offersChoices } from "./ConnectChoices";
import { useLoad } from "../workspace/useLoad";
import ConnectorAgents, { type AgentLook } from "./ConnectorAgents";
import ConnectorIcon from "./ConnectorIcon";
import { CustomConnectorEditDialog } from "./CustomConnectorDialog";
import GitHubSetupSteps, { setupUnfinished } from "./GitHubSetupSteps";
import {
  ADD_AGENTS,
  CONSOLE_CONNECT_NOTE,
  accessLastsLabel,
  brokenLine,
  replacedAppWarning,
  cardViewer,
  connectWay,
  connectedAsLine,
  connectorCardView,
  disconnectDescription,
  isConnected,
  isPasted,
  offNotice,
  personLine,
  revokeConfirmation,
  setUpPath,
  signInLabel,
  signInOutcomeMessage,
} from "./connectorProfile";
import KeyDialog from "./KeyDialog";
import PasteDialog from "./PasteDialog";
import SignInChoicesDialog from "./SignInChoicesDialog";
import { type Back, takeBackAfterSignIn, useLeaveToSignIn } from "./signIn";
import { githubThroughApp } from "@switch-console/switch-client/contracts/connectors";

const fetchCustomConnectorTools = (...args: Parameters<typeof connectorsClient.customConnectorTools>) => connectorsClient.customConnectorTools(...args);

const loadAvatarSettings = () => agentDirectory.avatarSettings();

/** Where the back button goes: the page that opened this one, when it said,
 * else the connector catalogue. */
const CATALOGUE: Back = { label: "Connectors", to: "/connectors" };

function arrival(state: unknown): { toast?: string; notice?: string | null } {
  return (state as { toast?: string; notice?: string | null } | null) ?? {};
}

function backOf(state: unknown): Back | null {
  const back = (state as { back?: Back } | null)?.back;
  return back && typeof back.to === "string" ? back : null;
}

/** A link out of Switch, opening in a new tab. */
function OutLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="inline-flex items-center gap-1 text-foreground underline underline-offset-2"
    >
      {children}
      <ExternalLink className="size-3.5" />
    </a>
  );
}

/** Who makes it, who added a custom one, its own pages and the connector
 * addresses, under its facts. A custom one with no pages offers whoever may
 * edit it to add them. */
function MoreAbout({ connection, onAddLinks }: { connection: ServiceConnection; onAddLinks: (() => void) | null }) {
  const { custom } = connection;
  const links = (Object.keys(LINK_LABEL) as (keyof typeof LINK_LABEL)[]).flatMap((field) => {
    const href = connection.links?.[field];
    return href ? [{ field, href }] : [];
  });
  if (!connection.publisher && links.length === 0 && connection.mcp_urls.length === 0 && !custom) return null;
  return (
    <div className="grid grid-cols-1 gap-6 border-t border-border pt-4 sm:grid-cols-3">
      {connection.publisher && <Fact label="Made by">{connection.publisher}</Fact>}
      {custom && (
        <Fact label="Added by">
          <span className="flex items-center gap-2">
            <UserAvatar name={custom.added_by.name} email="" />
            <span>
              <span className="block">{custom.added_by.name}</span>
              <span className="block text-xs text-foreground-muted">Added {formatDate(custom.added_at)}</span>
            </span>
          </span>
        </Fact>
      )}
      {(links.length > 0 || custom) && (
        <div className={custom ? undefined : "sm:col-span-2"}>
          <Fact label="More info">
            {links.length > 0 ? (
              <span className="flex flex-wrap gap-x-4 gap-y-1">
                {links.map(({ field, href }) => (
                  <OutLink key={field} href={href}>
                    {LINK_LABEL[field]}
                  </OutLink>
                ))}
              </span>
            ) : (
              <span className="flex flex-wrap items-center gap-2 text-foreground-muted">
                No links yet.
                {onAddLinks && (
                  <Button
                    size="sm"
                    variant="link"
                    className="h-auto p-0 text-foreground underline underline-offset-2"
                    onClick={onAddLinks}
                  >
                    Add links
                  </Button>
                )}
              </span>
            )}
          </Fact>
        </div>
      )}
      {connection.mcp_urls.length > 0 &&
        (custom ? (
          <div className="sm:col-span-3">
            <Fact label={connection.mcp_urls.length === 1 ? "Connector URL" : "Connector URLs"}>
              {connection.mcp_urls.map((url) => (
                <p key={url} className="font-mono text-xs break-all text-foreground-muted">
                  {url}
                </p>
              ))}
            </Fact>
          </div>
        ) : (
          <details className="sm:col-span-3">
            <summary className="cursor-pointer text-xs font-medium text-foreground-muted transition-colors hover:text-foreground">
              Technical details
            </summary>
            <div className="mt-2.5">
              <Fact label={connection.mcp_urls.length === 1 ? "Connector URL" : "Connector URLs"}>
                {connection.mcp_urls.map((url) => (
                  <p key={url} className="font-mono text-xs break-all text-foreground-muted">
                    {url}
                  </p>
                ))}
              </Fact>
            </div>
          </details>
        ))}
    </div>
  );
}

/** A key-based connector's keys, never shown back: one line naming what is
 * saved. Replacing them is in the page's actions. */
function KeysSaved({ connection }: { connection: ServiceConnection }) {
  const secrets = connection.key?.fields.filter((field) => field.secret).map((field) => field.label) ?? [];
  const named = secrets.length > 0 ? secrets.join(" and ") : "Your keys";
  return (
    <section aria-label="Keys" className="flex items-center gap-2.5 rounded-lg border border-border px-4 py-3">
      <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="shrink-0 text-foreground-muted">
        <path d="M20 6 9 17l-5-5" />
      </svg>
      <p className="text-sm">{named} saved. Switch never shows them again.</p>
    </section>
  );
}

/** Everyone else here connected to it, for a workspace admin. While the
 * workspace has it off, every connection is suspended: kept, and of no use to
 * an agent until it is turned back on. */
function ConnectedPeople({
  connection,
  people,
  workspaceName,
  onRevoke,
}: {
  connection: ServiceConnection;
  people: ConnectedPerson[];
  workspaceName: string;
  onRevoke: (person: ConnectedPerson) => void;
}) {
  const suspended = !connection.workspace_enabled;
  const others = people.filter((person) => person.can_revoke);
  return (
    <section aria-label={`Connected in ${workspaceName}`} className="flex flex-col gap-3">
      <h2 className="text-sm font-semibold text-foreground">Connected in {workspaceName}</h2>
      {others.length === 0 ? (
        <p className="text-sm text-foreground-muted">
          Nobody else in {workspaceName} has connected {connection.name}.
        </p>
      ) : (
        <div className="divide-y divide-border rounded-lg border border-border">
          {others.map((person) => (
            <div key={person.user_id} className="flex items-center gap-3 px-3 py-2.5" data-testid={`connected-${person.user_id}`}>
              <div className="min-w-0 flex-1">
                <p className="flex items-center gap-2 text-sm font-medium text-foreground">
                  {person.name}
                  {suspended && <Badge variant="secondary">Suspended</Badge>}
                  {person.status !== "active" && <Badge variant="destructive">Needs reconnecting</Badge>}
                </p>
                <p className="text-sm text-foreground-muted">{personLine(person, formatDate)}</p>
              </div>
              <Button size="sm" variant="ghost" className="text-destructive" onClick={() => onRevoke(person)}>
                Revoke
              </Button>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

/**
 * One connector, as Switch Console draws it: who you are connected as and
 * the one way to connect or disconnect, why it is off here if it is, the
 * facts about it, the agents using it, and for a workspace admin everyone
 * else connected, with Revoke. Opened from the catalogue and from Settings;
 * Back returns to whichever opened it.
 *
 * A key is pasted here, and so is a token (or keys) in place of a sign-in
 * that only Switch Console can finish. A sign-in at the vendor that returns to Switch
 * leaves from here and comes back here with `?sign_in=<id>`, which the page
 * reads to say how it ended. One that can only return to Switch Console's
 * listener finishes there; the page says so rather than offering a button
 * that can't finish.
 */
export default function ConnectorPage() {
  const { connectorId = "" } = useParams();
  // One connector's page starts afresh on another's: nothing read for the
  // first, such as its agents or its Disconnect, stays on the second.
  return <ConnectorProfile key={connectorId} connectorId={connectorId} />;
}

function ConnectorProfile({ connectorId }: { connectorId: string }) {
  const location = useLocation();
  const navigate = useNavigate();
  const { session, capabilities } = useAuth();
  const meId = session?.user.id ?? "";
  const workspaceName = session?.tenant?.name ?? "this workspace";
  const workspaceId = session?.tenant?.id ?? null;
  const admin = capabilities.administersWorkspace;

  const [connection, setConnection] = useState<ServiceConnection | null>(null);
  // The connectors that replace this one, by name, for its notice.
  const [replacements, setReplacements] = useState<{ slug: string; name: string }[]>([]);
  // The level the person picked to connect at; null until they pick one.
  const [pickedLevel, setPickedLevel] = useState<ConnectLevel | null>(null);
  const [askingLevel, setAskingLevel] = useState(false);
  const [own, setOwn] = useState<ServiceAgent[]>([]);
  const [inWorkspace, setInWorkspace] = useState<ServiceInWorkspace | null>(null);
  // Each agent's type and picture, by id, for the agent cards and picker: the
  // connector's own lists name the agents but not what they are or look like.
  const [agentLooks, setAgentLooks] = useState<ReadonlyMap<string, AgentLook>>(new Map());
  const avatars = useLoad(loadAvatarSettings);
  // Whether the agents and the people connected were read: until they are,
  // or when reading them failed, neither list is drawn, so a failure never
  // reads as "nobody uses it".
  const [listsLoaded, setListsLoaded] = useState(false);
  const [github, setGitHub] = useState<GitHubConnection | null>(null);
  const [githubError, setGitHubError] = useState<string | null>(null);
  const [missing, setMissing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // What connecting from the catalogue said, carried here with the page it opened.
  const [toast, setToast] = useState<string | null>(() => arrival(location.state).toast ?? null);
  const [notice, setNotice] = useState<string | null>(() => arrival(location.state).notice ?? null);
  const [keyDialog, setKeyDialog] = useState<"add" | "replace" | null>(null);
  const [pasteDialog, setPasteDialog] = useState<"add" | "replace" | null>(null);
  const [askingChoices, setAskingChoices] = useState(false);
  // How to sign in, for a vendor whose admin must approve Switch first.
  // Open again after a reload while a manual sign-in waits for its address.
  const [askingWay, setAskingWay] = useState(() => pendingManualSignIn(connectorId) !== null);
  const [disconnecting, setDisconnecting] = useState(false);
  const [revoking, setRevoking] = useState<ConnectedPerson | null>(null);
  const [turningOn, setTurningOn] = useState(false);
  const [connectingNone, setConnectingNone] = useState(false);
  const [editing, setEditing] = useState(false);
  const [removing, setRemoving] = useState(false);
  // What Switch could not revoke at the server once the connector was removed.
  const [leftToRevoke, setLeftToRevoke] = useState<string[] | null>(null);
  const { leaving, leave } = useLeaveToSignIn();
  const [signInError, setSignInError] = useState<string | null>(null);
  const [params, setParams] = useSearchParams();
  const returnedFrom = params.get("sign_in");
  // Just connected: Add agent opens once the agents are read. Kept here, not
  // in the address, so a reload after closing it does not open it again.
  const [askToAdd, setAskToAdd] = useState(() => params.has(ADD_AGENTS));
  const stopAsking = useCallback(() => setAskToAdd(false), []);
  useEffect(() => {
    if (!params.has(ADD_AGENTS)) return;
    const rest = new URLSearchParams(params);
    rest.delete(ADD_AGENTS);
    // What connecting said is shown once, not again on a reload.
    setParams(rest, { replace: true, state: { ...arrival(location.state), toast: undefined, notice: undefined } });
  }, [params, setParams, location.state]);
  // Back from the vendor's sign-in, the page arrives with no history state:
  // where Back led was kept for the way back.
  const [backAfterSignIn] = useState(() =>
    returnedFrom !== null && backOf(location.state) === null ? takeBackAfterSignIn(connectorId) : null,
  );
  const opener = backOf(location.state) ?? backAfterSignIn;
  const back = opener ?? CATALOGUE;
  // The sign-in already read: its outcome is dropped once read, so reading
  // it twice (a re-render, or React's development double effect) would say
  // it had expired.
  const read = useRef<string | null>(null);
  // The connector shown now, for an outcome read for one the page has since
  // moved on from, which then changes nothing.
  const shown = useRef(connectorId);

  const readGitHub = useCallback(() => {
    connectorsClient.gitHubConnection().then(
      (read) => {
        setGitHub(read);
        setGitHubError(null);
      },
      (err: unknown) => setGitHubError(err instanceof Error ? err.message : String(err)),
    );
  }, []);

  const load = useCallback(async () => {
    try {
      const all = await connectorsClient.serviceConnections();
      const found = all.find((entry) => entry.slug === connectorId);
      if (!found) {
        setMissing(true);
        return;
      }
      setConnection(found);
      const replacedBy = found.replaced_by ?? [];
      setReplacements(
        all
          .filter((entry) => replacedBy.includes(entry.slug))
          .map((entry) => ({ slug: entry.slug, name: entry.name })),
      );
      if (!found.enabled) return;
      const [agents, workspace, listed] = await Promise.all([
        connectorsClient.serviceAgents(connectorId),
        admin ? connectorsClient.serviceInWorkspace(connectorId) : Promise.resolve(null),
        agentDirectory.listEntries(),
      ]);
      setOwn(agents);
      setInWorkspace(workspace);
      setAgentLooks(
        new Map(listed.map((entry) => [entry.id, { type: entry.connector_type, iconUrl: entry.icon_url ?? null }])),
      );
      setListsLoaded(true);
      // What GitHub reaches is read only while connected: after a disconnect
      // the last reading is dropped rather than shown as still true.
      if (connectorId === "github" && found.status === "active") readGitHub();
      else setGitHub(null);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setListsLoaded(false);
    }
  }, [connectorId, admin, readGitHub]);

  const isGitHubPage = connectorId === "github";
  useEffect(() => {
    setGitHub(null);
    setGitHubError(null);
  }, [connectorId]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    shown.current = connectorId;
  }, [connectorId]);

  useEffect(() => {
    // Read once this connector is, so what is said names it.
    if (!returnedFrom || connection?.slug !== connectorId || read.current === returnedFrom) return;
    read.current = returnedFrom;
    const forId = connectorId;
    const name = connection.name;
    const stillHere = () => shown.current === forId;
    connectorsClient.signInOutcome(forId, returnedFrom)
      .then((outcome) => {
        if (stillHere()) {
          const said = signInOutcomeMessage(outcome, name);
          if (said.toast) setToast(said.toast);
          if (outcome.status === "connected") setAskToAdd(true);
          setSignInError(said.error);
          setNotice(outcome.warning);
        }
        return connectorsClient.dropSignIn(forId, returnedFrom).catch((err: unknown) =>
          // Left to expire on its own in minutes; nothing is lost.
          console.warn("Could not drop the finished sign-in", err),
        );
      })
      .catch((err: unknown) => {
        if (!stillHere()) return;
        setSignInError(
          err instanceof ApiError && err.status === 410
            ? `That ${name} sign-in has expired. Connect again.`
            : err instanceof Error
              ? err.message
              : String(err),
        );
      })
      .finally(() => {
        if (!stillHere()) return;
        void load();
        const rest = new URLSearchParams(params);
        rest.delete("sign_in");
        setParams(rest, { replace: true, state: opener === null ? location.state : { ...location.state, back: opener } });
      });
  }, [returnedFrom, connectorId, connection, load, params, setParams, location.state, opener]);

  // Where there is a level to pick, Connect asks it first.
  const connect = () => {
    setSignInError(null);
    if (connection !== null && connectLevels(connection).length > 1) {
      setAskingLevel(true);
      return;
    }
    connectOn(null);
  };

  // The level a sign-in asks for: the one picked, where the person picks
  // one, else null, for the highest the service offers.
  const connectAt = (found: ServiceConnection | null): ConnectLevel | null =>
    found === null || connectLevels(found).length < 2 ? null : pickedLevel;

  // On from the level, picked or not: the way to sign in, the sign-in's
  // choices, then the vendor.
  const connectOn = (level: ConnectLevel | null) => {
    if (connection?.manual_sign_in || connection?.web_allow_list) {
      setAskingWay(true);
      return;
    }
    if (connection?.sign_in_choices?.length) {
      setAskingChoices(true);
      return;
    }
    leave(connectorId, opener, {}, level).catch((err: unknown) =>
      setSignInError(err instanceof Error ? err.message : String(err)),
    );
  };

  const changed = (message: string | null, warning: string | null) => {
    if (message) setToast(message);
    setNotice(warning);
    void load();
  };

  const connectNone = async (name: string) => {
    setConnectingNone(true);
    try {
      await connectorsClient.connectCustomConnector(connectorId);
      changed(`Connected ${name}.`, null);
      setAskToAdd(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setConnectingNone(false);
    }
  };

  // The page is read again either way, so a refusal shows against what is true now.
  const turnOn = async (name: string) => {
    setTurningOn(true);
    let failure: string | null = null;
    try {
      const { warning } = await connectorsClient.setWorkspaceService(connectorId, true);
      setToast(`${name} is on in ${workspaceName}.`);
      setNotice(warning);
    } catch (err) {
      failure = err instanceof Error ? err.message : String(err);
    }
    await load();
    if (failure) setError(failure);
    setTurningOn(false);
  };

  const page = (children: ReactNode) => (
    <div className={SHARED_UI_CLASS}>
      <div className="mx-auto w-full max-w-[880px] space-y-4 py-2">{children}</div>
    </div>
  );
  const backButton = (
    <Button variant="ghost" size="sm" className="-ml-2 w-fit" onClick={() => navigate(back.to)}>
      <ArrowLeft className="size-4" />
      {back.label}
    </Button>
  );

  if (missing)
    return page(
      <>
        {backButton}
        <Alert variant="info">
          <AlertDescription>There is no connector named {connectorId}.</AlertDescription>
        </Alert>
      </>,
    );
  if (error && connection === null)
    return page(
      <>
        {backButton}
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      </>,
    );
  if (connection === null) return <CircularProgress />;

  const { custom } = connection;
  const connectedAs = connectedAsLine(connection);
  const way = connectWay(connection);
  // One not built yet is not off anywhere: there is nothing to turn on.
  const off = connection.enabled ? offNotice(connection, workspaceName) : null;
  const connected = isConnected(connection);
  const viewer = cardViewer(capabilities);
  const state = connectorCardView(
    connection,
    viewer,
    connection.category ?? "",
    false,
  );
  // A connector this server's policy keeps off offers nothing to press here.
  const disabledByPolicy = connection.unavailable_code === "key_never_expires";
  // Why it can't be connected from here now, said on the greyed button in its
  // place; null where it can, or where it isn't built yet.
  const blocked =
    !connection.enabled || connected || way !== null || disabledByPolicy
      ? null
      : (off?.text ?? state.detail ?? connection.unavailable_reason ?? "It can't be connected here.");
  const keyBased = connection.auth_type === "api_key";
  const broken = brokenLine(connection);
  const replaced = replacedAppWarning(connection, own.filter((agent) => agent.granted).length);
  // Not connected, with a sign-in and a token in its place: both are offered
  // side by side below, in place of the buttons here.
  // So are they where its sign-in waits on an app this server lacks: the
  // sign-in is shown as not set up, and the token is the way in.
  const choosing =
    !connected &&
    offersChoices(connection) &&
    (way === "web" || (way === "paste" && connection.sign_in_unavailable_reason !== null));
  // What a pasted connection is replaced with: pasted the same way where
  // that is still offered here, else the first way that is. So is a sign-in
  // through an app this server no longer has, which only a token mends.
  const replaceWith = isPasted(connection)
    ? (connection.paste.find((way) => way.method === connection.method) ?? connection.paste[0] ?? null)
    : connection.reconnect_code === "sign_in_unavailable"
      ? (connection.paste[0] ?? null)
      : null;
  // GitHub, working, may move between its App and a pasted token in place:
  // its agents' App grants are kept either way, giving no access while it
  // is on a token. Every other service's grants go with such a switch, so
  // it is not offered there.
  const switchesWay =
    connected &&
    broken === null &&
    connection.slug === "github" &&
    way === "web" &&
    connection.paste.some((offered) => offered.method === "token");
  const setUpAt = setUpPath(connection.app?.slug ?? connection.slug, viewer);
  // Other connectors take this one's place: it is not connected anew, and
  // the person is pointed at them.
  const replacedBy = connection.replaced_by ?? [];
  const superseded = replacedBy.length > 0;
  const levels = connectLevels(connection);
  // Said wherever the next step is signing in through the server's app.
  const inReview =
    connection.app_in_review === true && way === "web" && (!connected || broken !== null)
      ? (connection.publisher ?? connection.name)
      : null;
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

  return page(
    <div className="flex flex-col gap-8">
      <ConnectorProfileHeader
        Icon={ConnectorIcon}
        slug={connection.slug}
        name={connection.name}
        iconUrl={state.iconUrl}
        beta={Boolean(connection.beta)}
        badge={state.badge}
        tags={state.tags}
        description={state.description}
        back={{ label: back.label, onBack: () => navigate(back.to) }}
        actions={
          <>
            {state.quick === "set_up" && (
              <RouterLink to={setUpAt} className={buttonVariants()}>
                {FIX_LABEL.set_up}
              </RouterLink>
            )}
            {!connected && way === "key" && <Button onClick={() => setKeyDialog("add")}>Add keys</Button>}
            {!connected && way === "none" && (
              <Button onClick={() => void connectNone(connection.name)} disabled={connectingNone}>
                {connectingNone && <Spinner />}
                Connect {connection.name}
              </Button>
            )}
            {connected && keyBased && connection.key && (
              <Button variant="outline" onClick={() => setKeyDialog("replace")}>
                Replace keys
              </Button>
            )}
            {blocked !== null && state.quick !== "set_up" && (
              // A disabled button fires no events, so the reason sits on this.
              <span title={blocked}>
                <Button disabled>{keyBased ? "Add keys" : "Connect"}</Button>
              </span>
            )}
            {way === "web" &&
              (!connected || broken || (connection.slug !== "github" && !isPasted(connection))) &&
              !choosing &&
              !superseded && (
              <Button variant={connected ? "outline" : "default"} onClick={connect} disabled={leaving !== null}>
                {leaving !== null && <Spinner />}
                {connected ? "Reconnect" : `Connect ${connection.name}`}
              </Button>
            )}
            {!connected && way === "web" && connection.paste.length > 0 && !choosing && (
              <Button variant="ghost" onClick={() => setPasteDialog("add")} disabled={leaving !== null}>
                {connection.paste.some((offered) => offered.method === "token")
                  ? "Use a token instead"
                  : "Use keys instead"}
              </Button>
            )}
            {switchesWay && !isPasted(connection) && (
              <Button variant="ghost" onClick={() => setPasteDialog("add")} disabled={leaving !== null}>
                Use a token instead
              </Button>
            )}
            {switchesWay && isPasted(connection) && (
              <Button variant="ghost" onClick={connect} disabled={leaving !== null}>
                {leaving !== null && <Spinner />}
                Sign in with the GitHub App instead
              </Button>
            )}
            {!connected && way === "paste" && !choosing && (
              <Button onClick={() => setPasteDialog("add")}>Connect {connection.name}</Button>
            )}
            {connected && replaceWith && (
              <Button variant={broken ? "default" : "outline"} onClick={() => setPasteDialog("replace")}>
                {isPasted(connection)
                  ? replaceWith.method === "token"
                    ? "Replace token"
                    : "Replace keys"
                  : replaceWith.method === "token"
                    ? "Use a token"
                    : "Use keys"}
              </Button>
            )}
            {!connected && way === "console" && (
              <span className="text-sm text-foreground-muted" title={CONSOLE_CONNECT_NOTE}>
                Connect from Switch Console
              </span>
            )}
            {connection.can_revoke && (
              <Button variant="outline" onClick={() => setDisconnecting(true)}>
                Disconnect
              </Button>
            )}
            {custom?.can_edit && (
              <>
                <Button variant="outline" onClick={() => setEditing(true)}>
                  Edit
                </Button>
                <Button variant="outline" onClick={() => setRemoving(true)}>
                  Remove
                </Button>
              </>
            )}
          </>
        }
      >
        {connectedAs && <p className="text-sm">{connectedAs}</p>}
        {/* The workspace's own notice below says it, with the switch for whoever may. */}
        {/* A replaced connector can't be reconnected; its notice below says so. */}
        {broken && !replaced && !superseded && <p className="text-sm text-foreground-warning">{broken}</p>}
        {state.detail && state.detail !== broken && !off && (
          <p className="text-sm text-foreground-muted">{state.detail}</p>
        )}
        {!connected && way === "console" && <p className="text-sm text-foreground-muted">{CONSOLE_CONNECT_NOTE}</p>}
      </ConnectorProfileHeader>

      {superseded && (
        <Alert className="border-border *:[svg]:text-foreground-muted" data-testid="replaced-by-notice">
          <Replace aria-hidden />
          <AlertTitle>{connection.name} is now separate connectors</AlertTitle>
          <AlertDescription>
            <p>
              Connect{" "}
              {replacements.map((entry, index) => (
                <span key={entry.slug}>
                  {index > 0 && (index === replacements.length - 1 ? " and " : ", ")}
                  <RouterLink to={`/connectors/${entry.slug}`} className="underline">
                    {entry.name}
                  </RouterLink>
                </span>
              ))}{" "}
              instead, each for reading or for reading and writing.
              {connection.status === "active" &&
                ` Your ${connection.name} sign-in keeps working until you disconnect it.`}
              {broken && ` Your ${connection.name} sign-in stopped working, and it can't be reconnected.`}
            </p>
          </AlertDescription>
        </Alert>
      )}

      {replaced && (
        <Alert className="border-border *:[svg]:text-foreground-warning" data-testid="replaced-app-warning">
          <TriangleAlert aria-hidden />
          <AlertTitle>{replaced.title}</AlertTitle>
          <AlertDescription>{replaced.description}</AlertDescription>
        </Alert>
      )}
      {connected && connection.slug === "github" && isPasted(connection) && own.some((agent) => agent.grant?.reach) && (
        <Alert className="border-border *:[svg]:text-foreground-muted" data-testid="grants-paused-notice">
          <CirclePause aria-hidden />
          <AlertTitle>Repository grants are paused while GitHub is on a token</AlertTitle>
          <AlertDescription>Sign in with the GitHub App to resume them. Nothing needs granting again.</AlertDescription>
        </Alert>
      )}
      {off && (
        <ConnectorNotice
          action={
            off.fixedIn === "organization" && capabilities.administersOrganization ? (
              <RouterLink to="/settings/org/connectors" className={buttonVariants({ size: "sm", variant: "outline" })}>
                Organization settings
              </RouterLink>
            ) : off.fixedIn === "workspace" && admin ? (
              <Button size="sm" disabled={turningOn} onClick={() => void turnOn(connection.name)}>
                {turningOn && <Spinner />}
                Turn on
              </Button>
            ) : null
          }
        >
          {off.text}
          {/* Everyone may read the workspace's connector settings, so someone
              who can't change them is still pointed at where it is set. */}
          {off.fixedIn === "workspace" && !admin && (
            <>
              {" "}
              Set in{" "}
              <RouterLink to="/settings/connectors" className="underline underline-offset-2">
                Settings › Connectors
              </RouterLink>
              .
            </>
          )}
        </ConnectorNotice>
      )}
      {inReview && <AppInReviewNotice vendor={inReview} />}
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      {signInError && dismissable("destructive", signInError, () => setSignInError(null))}
      {signInError && connection.web_allow_list && (
        <AllowListAfterFailure name={connection.name} allowList={connection.web_allow_list} workspaceId={workspaceId} />
      )}
      {notice && dismissable("info", <LinkedText text={notice} />, () => setNotice(null))}

      {choosing && (
        <ConnectChoices
          connection={connection}
          leaving={leaving !== null}
          onSignIn={connect}
          onToken={() => setPasteDialog("add")}
          setUp={
            connection.server_setup_needed && capabilities.canManageConnectorApps ? (
              <div>
                <RouterLink to={setUpAt} className={buttonVariants({ variant: "outline" })}>
                  Set up the App
                </RouterLink>
              </div>
            ) : null
          }
        />
      )}

      {isGitHubPage && connection.status === "active" && listsLoaded && setupUnfinished(github, own.some((agent) => agent.granted)) && (
        <GitHubSetupSteps
          github={github}
          agentGranted={own.some((agent) => agent.granted)}
          canAddAgent={own.some((agent) => !agent.granted && agent.grantable)}
          onRefresh={readGitHub}
        />
      )}

      <ConnectorGeneral
        category={connection.category}
        // How one not built yet signs in, and for how long, is not known.
        facts={
          custom
            ? [
                { label: "Sign-in", value: signInLabel(connection) },
                { label: "Who can use it", value: audienceLabel(custom, workspaceName) },
              ]
            : connection.enabled && !disabledByPolicy
            ? [
                {
                  label: "Sign-in",
                  value:
                    githubThroughApp(connection) && github?.app ? (
                      <>
                        {signInLabel(connection)} (<GitHubAppLink app={github.app} />)
                      </>
                    ) : (
                      signInLabel(connection)
                    ),
                },
                { label: "Agent access lasts", value: accessLastsLabel(connection) },
              ]
            : []
        }
        note={
          connection.slug === "hubspot"
            ? "Permissions approved at HubSpot set the maximum access for this connector (View-only to read, or All / specific permissions to write). You can narrow each agent to Read, Write, or Destructive afterward."
            : null
        }
        more={
          <>
            {githubThroughApp(connection) && connection.status === "active" && github?.status === "connected" && (
              <ConnectorReach
                summary={reachSummary(github.installations)}
                note={
                  github.sso_hidden_organizations.length > 0
                    ? `Single sign-on hides ${github.sso_hidden_organizations.join(", ")}. Reconnect and authorize ${github.sso_hidden_organizations.length === 1 ? "it" : "them"}.`
                    : null
                }
                action={
                  github.install_url === null ? null : (
                    <a
                      href={github.install_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className={buttonVariants({ variant: "outline", size: "sm" })}
                    >
                      {github.installations.length > 0 ? "Manage on GitHub" : "Install on GitHub"}
                      <ExternalLink className="size-3.5" />
                    </a>
                  )
                }
              />
            )}
            <MoreAbout connection={connection} onAddLinks={custom?.can_edit ? () => setEditing(true) : null} />
          </>
        }
      />

      {connection.enabled && !custom && connection.grant_levels && connection.levels_from_vendor && (
        <section aria-label="What agents can do" className="flex flex-col gap-3">
          <h2 className="text-sm font-semibold text-foreground">What agents can do</h2>
          <p className="text-xs text-foreground-muted">
            Connecting sets the maximum access for {connection.name}. You choose Read, Write, or Destructive per agent
            afterward.
          </p>
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
            <div className="rounded-lg border border-border bg-background p-3">
              <div className="flex items-center gap-2">
                <span className="inline-flex size-6 items-center justify-center rounded-md bg-background-tertiary text-foreground">
                  <Eye className="size-3.5" aria-hidden />
                </span>
                <span className="text-sm font-medium text-foreground">Read</span>
                <Badge variant="outline" className="ml-auto text-[11px]">
                  Default
                </Badge>
              </div>
              <p className="mt-1.5 text-xs text-foreground-muted">
                View and search items without making changes.
              </p>
            </div>
            <div className="rounded-lg border border-border bg-background p-3">
              <div className="flex items-center gap-2">
                <span className="inline-flex size-6 items-center justify-center rounded-md bg-amber-500/15 text-amber-700 dark:text-amber-300">
                  <Pencil className="size-3.5" aria-hidden />
                </span>
                <span className="text-sm font-medium text-foreground">Write</span>
                <Badge variant="secondary" className="ml-auto text-[11px]">
                  Opt-in
                </Badge>
              </div>
              <p className="mt-1.5 text-xs text-foreground-muted">
                Create and update items when enabled per agent.
              </p>
            </div>
            <div className="rounded-lg border border-border bg-background p-3">
              <div className="flex items-center gap-2">
                <span className="inline-flex size-6 items-center justify-center rounded-md bg-destructive/12 text-destructive">
                  <ShieldAlert className="size-3.5" aria-hidden />
                </span>
                <span className="text-sm font-medium text-foreground">Destructive</span>
                <Badge variant="secondary" className="ml-auto text-[11px]">
                  Off by default
                </Badge>
              </div>
              <p className="mt-1.5 text-xs text-foreground-muted">
                Deletes and irreversible actions stay blocked unless explicitly confirmed.
              </p>
            </div>
          </div>
          {connection.slug === "stripe" && !connected && (
            <p className="text-xs text-foreground-muted">
              Tip: Connect a Stripe test-mode or sandbox account first to try it safely before using live data.
            </p>
          )}
        </section>
      )}

      {connected && connection.auth_type === "api_key" && connection.key && (
        <KeysSaved connection={connection} />
      )}

      {custom && (
        <CustomConnectorTools
          slug={connection.slug}
          name={connection.name}
          connected={connection.status === "active"}
          listTools={fetchCustomConnectorTools}
        />
      )}

      {connection.enabled && listsLoaded && (
        <ConnectorAgents
          connection={connection}
          own={own}
          workspace={inWorkspace?.agents ?? null}
          agentLooks={agentLooks}
          thirdPartyAvatars={avatars.data?.third_party_avatars_enabled ?? null}
          meId={meId}
          workspaceName={workspaceName}
          github={github}
          githubError={githubError}
          onReconnect={way === "web" && !superseded ? connect : null}
          onRefresh={() => void load()}
          onChanged={(warning) => changed(null, warning)}
          askToAdd={askToAdd}
          onAsked={stopAsking}
        />
      )}

      {listsLoaded && inWorkspace && (
        <ConnectedPeople
          connection={connection}
          people={inWorkspace.people}
          workspaceName={workspaceName}
          onRevoke={setRevoking}
        />
      )}

      {keyDialog && (
        <KeyDialog
          connection={connection}
          replacing={keyDialog === "replace"}
          onClose={() => setKeyDialog(null)}
          onSaved={(warning) => {
            setKeyDialog(null);
            changed(keyDialog === "replace" ? "Keys replaced." : `Connected ${connection.name}.`, warning);
            if (keyDialog === "add") setAskToAdd(true);
          }}
        />
      )}
      {askingLevel && (
        <ConnectLevelDialog
          connection={connection}
          levels={levels}
          agentsOn={own.filter((agent) => agent.granted).map((agent) => agent.name)}
          reconnecting={isConnected(connection)}
          onClose={() => setAskingLevel(false)}
          onContinue={(picked) => {
            setPickedLevel(picked);
            setAskingLevel(false);
            connectOn(picked);
          }}
        />
      )}
      {askingWay && (
        <ConnectWayDialog
          connection={connection}
          workspaceId={workspaceId}
          onClose={() => setAskingWay(false)}
          level={connectAt(connection)}
          onDirect={(choices) => leave(connectorId, opener, choices, connectAt(connection))}
          onUseToken={
            connection.paste.length > 0
              ? () => {
                  setAskingWay(false);
                  setPasteDialog("add");
                }
              : null
          }
          onConnected={() => {
            setAskingWay(false);
            setToast(`${connection.name} is connected.`);
            if (!connected) setAskToAdd(true);
            void load();
          }}
        />
      )}
      {askingChoices && (
        <SignInChoicesDialog
          connection={connection}
          onClose={() => setAskingChoices(false)}
          onContinue={(choices) => leave(connectorId, opener, choices, connectAt(connection))}
        />
      )}
      {pasteDialog && (
        <PasteDialog
          connection={connection}
          replacing={pasteDialog === "replace" && isPasted(connection)}
          onClose={() => setPasteDialog(null)}
          onSaved={(warning) => {
            setPasteDialog(null);
            changed(pasteDialog === "replace" ? `${connection.name} is reconnected.` : `Connected ${connection.name}.`, warning);
            if (pasteDialog === "add") setAskToAdd(true);
          }}
        />
      )}
      <ConfirmDialog
        open={disconnecting}
        title={`Disconnect ${connection.name}?`}
        description={
          replaceWith ? (
            <>
              Your agents lose {connection.name}: their grants on it are removed. Switch forgets your{" "}
              {replaceWith.label.toLowerCase()} but cannot revoke it, so it keeps working in {connection.name} until it
              expires or you delete it there.{" "}
              {replaceWith.manage_url ? (
                <a href={replaceWith.manage_url} target="_blank" rel="noopener noreferrer">
                  Delete it in {connection.name}
                </a>
              ) : (
                replaceWith.help_url && (
                  <a href={replaceWith.help_url} target="_blank" rel="noopener noreferrer">
                    How to delete it
                  </a>
                )
              )}
            </>
          ) : (
            disconnectDescription(
              connection.name,
              listsLoaded ? own.filter((agent) => agent.granted).length : null,
            )
          )
        }
        confirmLabel="Disconnect"
        tone="destructive"
        onConfirm={async () => {
          const { warning } = await connectorsClient.disconnectService(connection.slug);
          changed(`${connection.name} is disconnected.`, warning);
        }}
        onClose={() => setDisconnecting(false)}
      />
      {revoking && (
        <ConfirmDialog
          open
          {...revokeConfirmation(revoking, connection.name)}
          confirmLabel="Revoke"
          tone="destructive"
          onConfirm={async () => {
            const { warning } = await connectorsClient.revokeServiceConnection(connection.slug, revoking.user_id);
            changed(`${revoking.name} is disconnected from ${connection.name}.`, warning);
          }}
          onClose={() => setRevoking(null)}
        />
      )}
      {editing && custom && (
        <CustomConnectorEditDialog
          connector={{ ...connection, custom }}
          workspaceName={workspaceName}
          onClose={() => setEditing(false)}
          onSaved={() => {
            setEditing(false);
            changed("Saved.", null);
          }}
        />
      )}
      <ConfirmDialog
        open={removing}
        title={`Remove ${connection.name}?`}
        description={`Everyone connected to ${connection.name} is disconnected, and every agent loses access to it. Switch forgets its address and credentials. You can add it again later.`}
        confirmLabel="Remove"
        tone="destructive"
        onConfirm={async () => {
          const { warnings } = await connectorsClient.removeCustomConnector(connection.slug);
          if (warnings.length > 0) setLeftToRevoke(warnings);
          else navigate(back.to);
        }}
        onClose={() => setRemoving(false)}
      />
      <Dialog open={leftToRevoke !== null} onClose={() => navigate(back.to)} maxWidth="xs" fullWidth>
        <DialogTitle>{connection.name} is removed</DialogTitle>
        <DialogContent>
          {leftToRevoke?.map((warning, index) => (
            <DialogContentText key={index} sx={{ mt: index > 0 ? 1.5 : 0 }}>
              <LinkedText text={warning} />
            </DialogContentText>
          ))}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => navigate(back.to)}>Done</Button>
        </DialogActions>
      </Dialog>
      <SuccessSnackbar message={toast} onClose={() => setToast(null)} />
    </div>,
  );
}

/** The GitHub App this workspace signs in through, by its name on GitHub,
 * linked to its page there; the sign-in line before it says whose it is. */
function GitHubAppLink({ app }: { app: GitHubAppUsed }) {
  return (
    <a href={app.url} target="_blank" rel="noopener noreferrer" className="underline" data-testid="github-app-in-use">
      {app.slug}
    </a>
  );
}
