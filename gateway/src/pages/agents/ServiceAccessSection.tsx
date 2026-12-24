import "@switch-console/chat-ui/theme.css";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Chip,
  CircularProgress,
  Divider,
  FormControlLabel,
  Link,
  Paper,
  Radio,
  RadioGroup,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import { RepositoryChecklist } from "@switch-console/chat-ui/components/github-repositories";
import {
  OnOffGrant as TieredOnOffGrant,
  isReconnectError,
} from "@switch-console/chat-ui/components/service-grants";
import type { GrantableService } from "@switch-console/chat-ui/contracts/service-grants";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { withheldNotes } from "@switch-console/chat-ui/model/service-grants";
import { ExternalLink } from "lucide-react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";
import { Link as RouterLink, useLocation, useNavigate } from "react-router";
import type {
  GitHubConnection,
  GitHubInstallation,
  ServiceConnection,
  ServiceGrant,
  ServiceGrants,
} from "@switch-console/switch-client/contracts/connectors";
import { connectorsClient } from "../../data/clients";
import type { AgentDetail } from "@switch-console/switch-client/contracts/agents";
import { OWNER_ONLY_POLICY } from "@switch-console/switch-client/contracts/addressing";
import { agentDirectory } from "../../data/clients";
import { ApiError } from "../../data/gatewayCall";
import { useAuth } from "../../data/AuthContext";
import { cardWarning, reachWarning } from "../connectors/ConnectorAgents";
import { AccountChangedDialog, FixAccessDialog, GrantStatus, reachNames, RepositoryChips } from "../connectors/GrantReach";
import { githubThroughApp } from "@switch-console/switch-client/contracts/connectors";

type Access = "read" | "write";

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

function repositoryIds(resources: Record<string, unknown>): number[] {
  const ids = resources.repository_ids;
  return Array.isArray(ids) ? ids.filter((id): id is number => typeof id === "number") : [];
}

function installationOf(
  github: GitHubConnection | null,
  resources: Record<string, unknown>,
): GitHubInstallation | null {
  if (github?.status !== "connected") return null;
  return github.installations.find((i) => i.id === resources.installation_id) ?? null;
}

/** The names a GitHub grant kept when it was made; null for one made before
 * Switch kept them. */
export function storedRepositoryNames(grant: ServiceGrant): string[] | null {
  const names = grant.resources.repository_names;
  return Array.isArray(names) && names.every((n) => typeof n === "string") ? (names as string[]) : null;
}

/** The repositories a GitHub grant names, by full name: as kept with the
 * grant, else where the person can still see them. */
export function repositoryNames(github: GitHubConnection | null, grant: ServiceGrant): string[] {
  const stored = storedRepositoryNames(grant);
  if (stored) return stored;
  const installation = installationOf(github, grant.resources);
  return repositoryIds(grant.resources).map((id) => {
    const repository = installation?.repositories.find((r) => r.id === id);
    return repository ? repository.name : `repository ${id}`;
  });
}

/**
 * What an agent may use of its owner's service connections, shown to the
 * owner alone, who is the only one who can see or change it. GitHub's grant
 * names repositories, from its picker; a service whose agents use the owner's
 * own token is on or off, and says why when it cannot be turned on. Says
 * plainly who else can reach the agent, and so its grants, and what a GitHub
 * grant does and does not change on the machine it runs on.
 */
export default function ServiceAccessSection({
  agent,
  canGrant,
  onAgentUpdated,
}: {
  agent: AgentDetail;
  // Granting it more: refused for an agent not run from a known agent type.
  // The grants it has can be seen and removed regardless.
  canGrant: boolean;
  onAgentUpdated: () => void;
}) {
  const [queryClient] = useState(
    () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  );
  const [grants, setGrants] = useState<ServiceGrants | null>(null);
  const [hidden, setHidden] = useState(false);
  const [github, setGitHub] = useState<GitHubConnection | null>(null);
  const [githubError, setGitHubError] = useState<string | null>(null);
  const [services, setServices] = useState<ServiceConnection[]>([]);
  const [servicesError, setServicesError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reconnectErrorSlug, setReconnectErrorSlug] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [fixing, setFixing] = useState<ServiceGrant | null>(null);
  const [regranting, setRegranting] = useState<ServiceGrant | null>(null);
  const [busy, setBusy] = useState(false);

  // Whether the grants could be read: they cannot for someone else's agent,
  // whose grants are its owner's business, and the section then hides.
  const load = useCallback(async (): Promise<boolean> => {
    try {
      setGrants(await connectorsClient.serviceGrants(agent.id));
      return true;
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) setHidden(true);
      else setError(errorText(err));
      return false;
    }
  }, [agent.id]);

  const loadServices = useCallback(async (): Promise<ServiceConnection[] | null> => {
    try {
      const list = await connectorsClient.serviceConnections();
      setServices(list);
      return list;
    } catch (err) {
      setServicesError(errorText(err));
      return null;
    }
  }, []);

  // The viewer's own connections are read only once the grants show this is
  // their agent. GitHub's only while it is set up here: until then the server
  // has no connection to answer with, and the form says it is not set up.
  useEffect(() => {
    void load().then(async (own) => {
      if (!own) return;
      const list = await loadServices();
      if (list?.find((service) => service.slug === "github")?.server_setup_needed) return;
      connectorsClient.gitHubConnection().then(setGitHub, (err: unknown) => setGitHubError(errorText(err)));
    });
  }, [load, loadServices]);

  if (hidden) return null;

  const act = async (
    run: () => Promise<{ warning?: string | null } | void>,
    serviceSlug?: string,
  ) => {
    setBusy(true);
    setError(null);
    setReconnectErrorSlug(null);
    setNotice(null);
    try {
      const result = await run();
      if (result && result.warning) setNotice(result.warning);
      await load();
    } catch (err) {
      if (serviceSlug && isReconnectError(err)) {
        setReconnectErrorSlug(serviceSlug);
      } else {
        setError(errorText(err));
      }
    } finally {
      setBusy(false);
    }
  };

  const githubGrant = grants?.grants.find((g) => g.service === "github") ?? null;
  // Services whose agents use the owner's own token: on or off, nothing to choose.
  const onOff = services.filter((service) => service.enabled && service.pass_through);
  const onOffSlugs = new Set(onOff.map((service) => service.slug));
  const githubService = services.find((service) => service.slug === "github") ?? null;
  // GitHub connected with a pasted token is on or off, among the others.
  const githubApp = githubService === null || githubThroughApp(githubService);
  // Why GitHub can't be granted here at all, said where its form would be.
  const githubBlocked = githubService === null ? null : serviceBlockedReason(githubService);

  return (
    <>
      <Divider />
      <Stack spacing={1.5}>
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          What this agent may use of your own connectors. Its sessions are given
          short-lived access for what you grant, and nothing else.
        </Typography>
        {error && <Alert severity="error">{error}</Alert>}
        {notice && <Alert severity="info">{notice}</Alert>}
        {grants === null && !error && <CircularProgress size={20} />}
        {grants !== null && !canGrant && (
          <Alert severity="info">
            New grants are only for an agent run from a known agent type. What it
            has been granted can still be removed.
          </Alert>
        )}

        {grants?.addressing_open && grants.grants.length > 0 && (
          <Alert
            severity="warning"
            action={
              <Button
                color="inherit"
                size="small"
                disabled={busy}
                onClick={() =>
                  void act(async () => {
                    await agentDirectory.setAddressingPolicy(agent.id, OWNER_ONLY_POLICY);
                    onAgentUpdated();
                  })
                }
              >
                Make owner-only
              </Button>
            }
          >
            Anyone who can address {agent.name} can have it use these grants. Owner-only
            stops that: only you can address it. It still reads what others write in
            shared rooms and posts results there.
          </Alert>
        )}

        {grants?.grants.filter((grant) => !onOffSlugs.has(grant.service)).map((grant) => {
          const service = services.find((candidate) => candidate.slug === grant.service);
          // Until the connectors are read, or where they can't be, the grant
          // still says what it knows of itself.
          const warning = service
            ? cardWarning(grant, service)
            : grant.account_changed
              ? { text: `No access · granted as another ${grant.name} account`, tone: "warning" as const, fixable: true }
              : grant.reach
                ? reachWarning(grant.reach)
                : null;
          // A grant made as another account is fixed by granting it again,
          // which takes what Change does here.
          const fixable =
            warning?.fixable === true &&
            (!grant.account_changed ||
              (canGrant && (grant.service !== "github" || (githubApp && githubBlocked === null))));
          return (
          <Paper key={grant.service} variant="outlined" sx={{ p: 1.5 }}>
            <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
              <Typography variant="subtitle2" sx={{ flexGrow: 1 }}>
                {grant.name}
              </Typography>
              <Chip
                size="small"
                variant="outlined"
                label={grant.access === "write" ? "Read and write" : "Read"}
              />
              {fixable && (
                <Button
                  size="small"
                  variant="outlined"
                  disabled={busy}
                  onClick={() => (grant.account_changed ? setRegranting(grant) : setFixing(grant))}
                >
                  Fix access
                </Button>
              )}
              {canGrant && grant.service === "github" && githubBlocked === null && (
                <Button size="small" disabled={busy} onClick={() => setEditing(true)}>
                  Change
                </Button>
              )}
              <Button
                size="small"
                color="error"
                disabled={busy}
                title={REMOVED_NOTE}
                onClick={() =>
                  void act(async () => {
                    const { warning } = await connectorsClient.removeServiceGrant(agent.id, grant.service);
                    return { warning: [warning, REMOVED_NOTE].filter(Boolean).join(" ") };
                  })
                }
              >
                Remove
              </Button>
            </Stack>
            <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
              {grant.summary}
            </Typography>
            {grant.access === "write" && readOnlyReasonFor(services, grant.service) && (
              <Alert severity="warning" sx={{ mt: 1 }}>
                {readOnlyReasonFor(services, grant.service)}
              </Alert>
            )}
            {grant.service === "github" && (
              <RepositoryChips
                {...(grant.reach
                  ? reachNames(grant.reach)
                  : { names: repositoryNames(github, grant), missing: new Set<string>() })}
              />
            )}
            {warning && (
              <Box sx={{ mt: 1 }} data-testid={`grant-warning-${grant.service}`}>
                <GrantStatus tone={warning.tone} text={warning.text} />
              </Box>
            )}
            {!grant.account_changed &&
              withheldNotes(grant).map((note) => (
                <Alert
                  key={note.text}
                  severity="info"
                  sx={{ mt: 1 }}
                  data-testid={`grant-withheld-${grant.service}`}
                  action={
                    note.link && (
                      <Button
                        size="small"
                        component={Link}
                        href={note.link.url}
                        target="_blank"
                        rel="noopener noreferrer"
                        endIcon={<ExternalLink size={12} />}
                      >
                        {note.link.label}
                      </Button>
                    )
                  }
                >
                  {note.text}
                </Alert>
              ))}
          </Paper>
          );
        })}

        {servicesError && <Alert severity="error">{servicesError}</Alert>}
        {grants &&
          onOff.map((service) => {
            const existing = grants.grants.find((grant) => grant.service === service.slug) ?? null;
            if (service.grant_levels && service.levels_from_vendor) {
              return (
                <TieredGrantRow
                  key={service.slug}
                  queryClient={queryClient}
                  agentId={agent.id}
                  agentName={agent.name}
                  service={service}
                  existing={existing}
                  busy={busy || (!canGrant && existing === null)}
                  reconnectRequired={reconnectErrorSlug === service.slug}
                  onReconnectNeeded={loadServices}
                  act={act}
                />
              );
            }
            return (
              <OnOffGrant
                key={service.slug}
                service={service}
                grant={existing}
                agentName={agent.name}
                busy={busy}
                canTurnOn={canGrant}
                onTurnOn={() =>
                  void act(() => connectorsClient.setServiceGrant(agent.id, service.slug, { access: null, resources: {} }))
                }
                onTurnOff={() => void act(() => connectorsClient.removeServiceGrant(agent.id, service.slug))}
              />
            );
          })}

        {grants && canGrant && githubApp && githubBlocked !== null && (
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            {githubService && <BlockedReason reason={githubBlocked} service={githubService} />}
          </Typography>
        )}
        {grants && canGrant && githubApp && githubBlocked === null && (editing || !githubGrant) && (
          <GitHubGrantForm
            backLabel={agent.name}
            agentName={agent.name}
            github={github}
            githubError={githubError}
            current={githubGrant}
            readOnlyReason={githubService?.read_only_reason ?? null}
            busy={busy}
            onCancel={githubGrant ? () => setEditing(false) : null}
            onSave={(access, resources) =>
              void act(async () => {
                const result = await connectorsClient.setServiceGrant(agent.id, "github", { access, resources });
                setEditing(false);
                return result;
              })
            }
          />
        )}

        {githubApp && <GitHubNotes />}
      </Stack>
      {regranting && (
        <AccountChangedDialog
          agentName={agent.name}
          service={regranting.name}
          login={services.find((service) => service.slug === regranting.service)?.external_identity ?? null}
          busy={busy}
          onReconnect={`/connectors/${regranting.service}`}
          regrantLabel={regranting.service === "github" ? "Choose repositories" : "Grant again"}
          onRegrant={() => {
            const chosen = regranting;
            setRegranting(null);
            if (chosen.service === "github") setEditing(true);
            else void act(() => connectorsClient.setServiceGrant(agent.id, chosen.service, { access: null, resources: {} }));
          }}
          onRemove={() => {
            const chosen = regranting;
            setRegranting(null);
            void act(async () => {
              const { warning } = await connectorsClient.removeServiceGrant(agent.id, chosen.service);
              return { warning: [warning, REMOVED_NOTE].filter(Boolean).join(" ") };
            });
          }}
          onClose={() => setRegranting(null)}
        />
      )}
      {fixing && (
        <FixAccessDialog
          agentId={agent.id}
          agentName={agent.name}
          grant={fixing}
          onReconnect={null}
          onClose={() => setFixing(null)}
          onChanged={() => void load()}
        />
      )}
    </>
  );
}

/**
 * What turning on a service whose agents use the owner's own token means, and
 * how long turning it off takes: Switch stops handing it out within a minute,
 * and a token that lives longer may keep working at the vendor until it
 * expires. Whether disconnecting ends it sooner is the vendor's to say, so the
 * note does not promise it; the disconnect's own warning says what it could
 * not take back. A service connected with a key hands out the key itself,
 * which does not expire, so its note says only how far the key reaches.
 */
export function onOffGrantNote(
  agentName: string,
  service: Pick<ServiceConnection, "name" | "token_lifetime" | "key" | "auth_type">,
): string {
  const { name } = service;
  const off = `Turning it off stops its sessions using ${name} within a minute.`;
  if (sharesIntegrationIdentity(service))
    return `On, ${agentName} uses ${name}. ${integrationIdentityNote(name)} ${off}`;
  if (service.key)
    return `On, ${agentName} uses ${name} with your key, as far as the key allows. ${off}`;
  const note = `On, ${agentName} acts as you at ${name}, with everything your ${name} connector allows. ${off}`;
  if (service.token_lifetime === null || service.token_lifetime <= 3600) return note;
  const hours = Math.ceil(service.token_lifetime / 3600);
  return `${note} A token already handed out may keep working at ${name} until it expires, up to ${hours} hours after it was handed out.`;
}

/**
 * Why the service can't be used by agents here at all, whoever is connected:
 * the server's own reason first, then the workspace's switch, worded as the
 * server's refusal is. Null when neither stops it.
 */
export function serviceBlockedReason(
  service: Pick<ServiceConnection, "name" | "unavailable_reason" | "workspace_enabled">,
): string | null {
  if (service.unavailable_reason !== null) return service.unavailable_reason;
  if (!service.workspace_enabled)
    return `${service.name} is not enabled in this workspace. Ask a workspace admin; they switch it on in Settings › Connectors.`;
  return null;
}

/**
 * Why a service can be granted for reading only on this server, which a
 * write grant on it made before gets no token for; null where writing can
 * be granted too.
 */
export function readOnlyReasonFor(
  services: Pick<ServiceConnection, "slug" | "read_only_reason">[],
  slug: string,
): string | null {
  return services.find((service) => service.slug === slug)?.read_only_reason ?? null;
}

export const BY_COMMAND = "It's set up with the switch-connector-apps command, where Switch runs.";

/** Whom to ask, on a deployment whose connector apps its organization's
 * admins set up in the dashboard. */
export const BY_ORGANIZATION_ADMIN =
  "An admin of your organization sets it up in Organization settings › Connector apps.";

/** What the server's reason for a service waiting on its connector app
 * becomes on a deployment whose one organization's admins set the apps up:
 * its own names whoever runs Switch. */
export function setUpByOrganizationAdmin(name: string): string {
  return `${name}'s connector app isn't set up here yet. ${BY_ORGANIZATION_ADMIN}`;
}

/** Why a service can't be granted and, for one waiting on its connector
 * app, what to do about it: whoever may set up the deployment's connector
 * apps is led to them, in Organization settings. Anyone else is told who
 * sets it up: an admin of their organization while it is the deployment's
 * only one, in place of the server's reason; or else, as on a server that
 * does not say which, whoever runs Switch, with its command. */
function BlockedReason({ reason, service }: { reason: string; service: ServiceConnection }) {
  const { capabilities } = useAuth();
  if (!service.server_setup_needed) return <>{reason}</>;
  if (capabilities.canManageConnectorApps)
    return (
      <>
        {reason}
        <SetUpLink to="/settings/org/connector-apps" />
      </>
    );
  if (capabilities.connectorAppsInDashboard) return <>{setUpByOrganizationAdmin(service.name)}</>;
  return (
    <>
      {reason} <span>{BY_COMMAND}</span>
    </>
  );
}

function SetUpLink({ to }: { to: string }) {
  return (
    <Button component={RouterLink} to={to} size="small" sx={{ ml: 1 }}>
      Set up
    </Button>
  );
}

/** Where to connect a service before granting it: its own page, which
 * connects it or says how, and leads back here, named `backLabel`. */
function ConnectFirst({ slug, what, backLabel }: { slug: string; what: string; backLabel: string | null }) {
  const { pathname } = useLocation();
  return (
    <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
      {what}.
      <Button
        component={RouterLink}
        to={`/connectors/${slug}`}
        state={backLabel === null ? undefined : { back: { label: backLabel, to: pathname } }}
        size="small"
        sx={{ ml: 1 }}
      >
        Connect
      </Button>
    </Typography>
  );
}

function TieredGrantRow({
  queryClient,
  agentId,
  agentName,
  service,
  existing,
  busy,
  reconnectRequired,
  onReconnectNeeded,
  act,
}: {
  queryClient: QueryClient;
  agentId: string;
  agentName: string;
  service: ServiceConnection;
  existing: ServiceGrant | null;
  busy: boolean;
  reconnectRequired: boolean;
  onReconnectNeeded: () => void;
  act: (
    run: () => Promise<{ warning?: string | null } | void>,
    serviceSlug?: string,
  ) => Promise<void>;
}) {
  const navigate = useNavigate();
  const grantable: GrantableService = {
    ...service,
    status: service.status === "active" ? "connected" : service.status,
    replaced_by: service.replaced_by ?? [],
    connect_levels: service.connect_levels ?? [],
  };
  return (
    <QueryClientProvider client={queryClient}>
      <div className={SHARED_UI_CLASS}>
        <TieredOnOffGrant
          service={grantable}
          grant={existing}
          agentName={agentName}
          busy={busy}
          onTurnOn={(access) =>
            void act(
              () => connectorsClient.setServiceGrant(agentId, service.slug, { access, resources: {} }),
              service.slug,
            )
          }
          onTurnOff={() =>
            void act(() => connectorsClient.removeServiceGrant(agentId, service.slug), service.slug)
          }
          onSetDestructive={(mode, allowedTools) =>
            void act(
              () =>
                connectorsClient.setServiceGrant(agentId, service.slug, {
                  access: "write",
                  resources: {},
                  destructive_mode: mode,
                  allowed_destructive_tools: allowedTools,
                }),
              service.slug,
            )
          }
          onReconnect={() => navigate(`/connectors/${encodeURIComponent(service.slug)}`)}
          onReconnectNeeded={onReconnectNeeded}
          reconnectRequired={reconnectRequired}
          readToolLevels={() => connectorsClient.toolLevels(service.slug)}
        />
      </div>
    </QueryClientProvider>
  );
}

/** A service whose agents use the owner's own token: on or off, at the connection's level. */
function OnOffGrant({
  service,
  grant,
  agentName,
  busy,
  canTurnOn,
  onTurnOn,
  onTurnOff,
}: {
  service: ServiceConnection;
  grant: ServiceGrant | null;
  agentName: string;
  busy: boolean;
  canTurnOn: boolean;
  onTurnOn: () => void;
  onTurnOff: () => void;
}) {
  const connected = service.status === "active";
  // Said whether or not it is on: on, the grant does nothing until it changes.
  const blocked = serviceBlockedReason(service);
  // A grant can be turned off whatever the server's state; on needs a usable connection.
  const blocksOn = grant === null && (!canTurnOn || !connected || blocked !== null);
  return (
    <Paper variant="outlined" sx={{ p: 1.5 }}>
      <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
        <Typography variant="subtitle2" sx={{ flexGrow: 1 }}>
          {service.name}
        </Typography>
        <Chip size="small" variant="outlined" label={grant ? "On" : "Off"} />
        <Switch
          checked={grant !== null}
          disabled={busy || blocksOn}
          onChange={(_, on) => (on ? onTurnOn() : onTurnOff())}
          slotProps={{ input: { "aria-label": `${service.name} for ${agentName}` } }}
        />
      </Stack>
      {grant && (
        <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
          {grant.summary}
        </Typography>
      )}
      {/* Only while it works: a broken organization app says why below. */}
      {service.app_source === "organization" && service.unavailable_reason === null && (
        <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
          Signs in through your organization&apos;s {service.name} app.
        </Typography>
      )}
      {blocked && (
        <Typography variant="body2" sx={{ color: "text.secondary", mt: 0.5 }}>
          <BlockedReason reason={blocked} service={service} />
        </Typography>
      )}
      {!grant && !connected && !blocked && (
        <ConnectFirst slug={service.slug} what={`To turn ${service.name} on, first connect it`} backLabel={agentName} />
      )}
      <Typography variant="caption" sx={{ color: "text.secondary", display: "block", mt: 0.5 }}>
        {onOffGrantNote(agentName, service)}
      </Typography>
    </Paper>
  );
}

export function GitHubGrantForm({
  github,
  githubError,
  current,
  readOnlyReason,
  busy,
  onCancel,
  onSave,
  agentName,
  backLabel = null,
}: {
  github: GitHubConnection | null;
  /** The agent the grant is for, named in the checklist's heading. */
  agentName: string;
  githubError: string | null;
  current: Pick<ServiceGrant, "access" | "resources"> | null;
  /** Why the server's App lets agents read only; null where pushing can be granted. */
  readOnlyReason: string | null;
  busy: boolean;
  onCancel: (() => void) | null;
  onSave: (access: Access, resources: Record<string, unknown>) => void;
  /** What the GitHub page's back button names, leading back here; null
   *  where this already is a connector's page. */
  backLabel?: string | null;
}) {
  const [access, setAccess] = useState<Access>(current?.access ?? "read");
  const [installationId, setInstallationId] = useState<number | null>(
    typeof current?.resources.installation_id === "number"
      ? current.resources.installation_id
      : null,
  );
  const [selected, setSelected] = useState<number[]>(
    current ? repositoryIds(current.resources) : [],
  );

  if (githubError) return <Alert severity="error">{githubError}</Alert>;
  if (github === null) return <CircularProgress size={20} />;
  if (github.status === "not_connected")
    return (
      <ConnectFirst slug="github" what="To grant GitHub, first connect your GitHub account" backLabel={backLabel} />
    );

  if (github.installations.length === 0)
    return (
      <Alert severity="info">
        Install the GitHub App to pick repositories.{" "}
        {github.install_url && (
          <Link href={github.install_url} target="_blank" rel="noopener noreferrer">
            Install on GitHub
          </Link>
        )}
      </Alert>
    );

  const only = github.installations.length === 1 ? github.installations[0] : null;
  // A saved account the App is no longer installed on falls back to the one left.
  const installation = github.installations.find((i) => i.id === installationId) ?? only;
  const reachable = installation
    ? selected.filter((id) => installation.repositories.some((r) => r.id === id))
    : [];

  return (
    <Paper variant="outlined" sx={{ p: 1.5 }}>
      <Stack spacing={1.5}>
        <Typography variant="subtitle2">
          {current ? "Change the GitHub grant" : "Grant GitHub"}
        </Typography>
        {only === null && (
          <Autocomplete
            size="small"
            options={github.installations}
            getOptionLabel={(option) => option.account}
            value={installation}
            onChange={(_, value) => {
              setInstallationId(value?.id ?? null);
              setSelected([]);
            }}
            renderInput={(params) => <TextField {...params} label="GitHub account" />}
          />
        )}
        {installation && (
          <div className={SHARED_UI_CLASS}>
            <RepositoryChecklist
              key={installation.id}
              repositories={installation.repositories}
              selected={reachable}
              onChange={setSelected}
              label={`Repositories ${agentName} can use`}
            />
          </div>
        )}
        {github.install_url && (
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            Missing one?{" "}
            <Link href={github.install_url} target="_blank" rel="noopener noreferrer">
              Manage on GitHub
            </Link>
          </Typography>
        )}
        <RadioGroup
          row
          value={access}
          onChange={(e) => setAccess(e.target.value as Access)}
        >
          <FormControlLabel value="read" control={<Radio size="small" />} label="Read" />
          <FormControlLabel
            value="write"
            control={<Radio size="small" />}
            label="Read and push"
            disabled={readOnlyReason !== null}
          />
        </RadioGroup>
        {readOnlyReason && (
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            {readOnlyReason}
          </Typography>
        )}
        <Box sx={{ display: "flex", gap: 1 }}>
          <Button
            variant="contained"
            size="small"
            disabled={busy || !installation || reachable.length === 0}
            onClick={() =>
              onSave(access, { installation_id: installation!.id, repository_ids: reachable })
            }
          >
            {current ? "Save" : "Grant"}
          </Button>
          {onCancel && (
            <Button size="small" onClick={onCancel}>
              Cancel
            </Button>
          )}
        </Box>
      </Stack>
    </Paper>
  );
}

/** What removing a grant does, and what it does not. */
export const REMOVED_NOTE =
  "Removing a grant stops Switch giving this access. On a device, the agent may still use the device's own sign-in, and the session says so when it does.";

/** What a GitHub grant changes on the machine the agent runs on, and what it does not. */
export function GitHubNotes() {
  return (
    <Box component="ul" sx={{ m: 0, pl: 2.5, color: "text.secondary", typography: "body2" }}>
      <li>Pushes, pull requests, issues and comments show as the Switch GitHub App, not you.</li>
      <li>
        Used first for this agent over HTTPS. For repositories outside the grant, or if Switch
        can&apos;t provide it, your own GitHub login is used and the session says so. SSH still uses
        your keys.
      </li>
      <li>On your computer, the agent can still use anything you&apos;re signed in to.</li>
      <li>Not available on Windows yet.</li>
    </Box>
  );
}

/**
 * Whether agents granted `service` use keys handed to their session host (an
 * API user's, as Marketo's), which act as that one integration identity.
 */
export function sharesIntegrationIdentity(
  service: Pick<ServiceConnection, "auth_type" | "token_lifetime">,
): boolean {
  return service.auth_type === "api_key" && service.token_lifetime !== null;
}

export function integrationIdentityNote(name: string): string {
  return `Agents share an integration identity in ${name}. Individual requests are not attributed to your personal account.`;
}
