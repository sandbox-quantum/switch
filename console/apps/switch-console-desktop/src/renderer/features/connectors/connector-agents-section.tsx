import { withheldNotes } from '@switch-console/chat-ui/model/service-grants';
import { Alert, AlertDescription, AlertTitle } from '@switch-console/chat-ui/primitives/alert';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { CirclePause, ExternalLink, Info, Plus, Search, TriangleAlert, X } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { useEffect, useRef, useState } from 'react';
import { agentsStore } from '@renderer/features/locations/stores/agents-store';
import { localAgentTabStore } from '@renderer/features/locations/stores/local-agent-tabs';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { AgentAvatar } from '@renderer/lib/components/agent-avatar';
import { agentProviderLabel } from '@renderer/lib/components/agent-mark';
import { agentProviderLabelFor } from '@renderer/lib/components/agent-picker';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { openExternalUrl } from '@renderer/lib/open-external';
import { useWorkspaceAgents } from '@renderer/lib/stores/use-workspace-agents';
import {
  InputGroup,
  InputGroupAddon,
  InputGroupButton,
  InputGroupInput,
} from '@renderer/lib/ui/input-group';
import { cn } from '@renderer/utils/utils';
import {
  type ConnectionAgent,
  type ConnectionCatalogEntry,
  githubThroughApp,
} from '@shared/core/switch-servers/connection-catalog';
import { agentLinkFor, openAgentConnections } from './agent-links';
import {
  useConnectionAgents,
  useGitHubConnection,
  useReloadConnectors,
} from './connectors-queries';
import { NO_REPOSITORIES_NOTE } from './github-access';
import {
  type GitHubGrantChoice,
  connectedGitHub,
  emptyGitHubGrant,
  githubGrantResources,
} from './github-grant';
import { GitHubGrantPicker } from './github-grant-picker';
import {
  OPEN_AGENT_NOTE,
  addAgentIntro,
  addableAgents,
  agentsSummary,
  agentsUnlistedText,
  noAddableAgentsText,
  noAgentsText,
  offersAddAgent,
  staleGrantsText,
  usesService,
} from './grant-agents';
import { type GrantTrouble, fixNotice, grantTrouble } from './grant-trouble';
import { useConnectService } from './use-connect-service';

/** How many repositories a GitHub grant names: "2 repositories"; null where it names none. */
function grantedRepositories(agent: ConnectionAgent): string | null {
  const ids = agent.grant?.resources.repository_ids;
  if (!Array.isArray(ids) || ids.length === 0) return null;
  return `${ids.length} ${ids.length === 1 ? 'repository' : 'repositories'}`;
}

/** What the agent may do with it, as the web's cards say it; null for a
 * connector that hands over the person's own sign-in. */
function grantedAccess(agent: ConnectionAgent, passThrough: boolean): string | null {
  if (passThrough || !agent.grant) return null;
  return agent.grant.access === 'write' ? 'Read and write' : 'Read';
}

/** What turning one agent off last said: a warning, or why it failed. */
interface Removal {
  agentId: string | null;
  error: string | null;
  warning: string | null;
}

const NO_REMOVAL: Removal = { agentId: null, error: null, warning: null };

/**
 * The agents using the connector, drawn as a room's participants are: a
 * heading with the count, a card per agent, and an "Add agent" that opens a
 * search of the person's other agents under the cards. Adding one turns the
 * service on for it there and then; the cross on a card turns it off again.
 * A card opens the agent's Connections; an agent from another Console has
 * no page here, so its card is plain.
 */
export const ConnectorAgentsSection = observer(function ConnectorAgentsSection({
  serverId,
  workspaceId,
  connection,
  connected,
  adding,
  onAddingChange,
  notice,
}: {
  serverId: string;
  workspaceId: string;
  connection: ConnectionCatalogEntry;
  /** The person has a usable connection, so agents can be added. */
  connected: boolean;
  adding: boolean;
  onAddingChange: (adding: boolean) => void;
  /** What connecting left to say, shown above the search while it is open. */
  notice: string | null;
}) {
  const name = connection.name;
  const agents = useConnectionAgents(workspaceId, connection.slug);
  const remote = useWorkspaceAgents(workspaceId);
  const iconFor = (agentId: string) =>
    remote.data?.find((agent) => agent.id === agentId)?.iconUrl ?? null;
  const usedBy = agents.data?.filter(usesService) ?? [];
  const stale = agents.data?.filter((agent) => agent.granted && !usesService(agent)) ?? [];
  const reload = useReloadConnectors(workspaceId);
  const github = connection.slug === 'github';
  // GitHub's grants made for another account get cards of their own, with
  // the way to fix them; any other connector's are named in one line.
  const cards = github ? (agents.data?.filter((agent) => agent.granted) ?? []) : usedBy;
  const staleNamed = github ? [] : stale;
  const connect = useConnectService(serverId, workspaceId);
  const showFix = useShowModal('fixGitHubAccessModal');
  const showAccountChanged = useShowModal('accountChangedModal');
  const githubConnection = useGitHubConnection(workspaceId, github && connected);
  const login =
    connectedGitHub(githubConnection.data)?.login ?? connection.external_identity ?? null;
  const reconnect = () => connect(connection, 'reconnect', () => {});
  const fixOf = (agent: ConnectionAgent, trouble: GrantTrouble | null): (() => void) | null => {
    if (!github || !trouble?.fixable) return null;
    if (agent.account_changed === true)
      return () =>
        showAccountChanged({ workspaceId, connection, agent, login, onReconnect: reconnect });
    const reach = agent.grant?.reach;
    if (!reach) return null;
    return () =>
      showFix({
        workspaceId,
        agentId: agent.agent_id,
        agentName: agent.name,
        reach,
        onReconnect: reconnect,
      });
  };
  // One notice, not closable: it stands until every grant it counts is
  // fixed, and counts only grants whose card offers Fix access.
  const fixBanner = fixNotice(
    connection.name,
    cards
      .filter((agent) => fixOf(agent, grantTrouble(agent, connection)) !== null)
      .map((agent) => agent.name)
  );
  // The person's GitHub grants are checked with GitHub once as the page
  // opens, so a repository taken off the App since shows here before an
  // agent next asks for a token. Switch asks GitHub at most every 30 seconds.
  const checked = useRef(false);
  const [checkFailed, setCheckFailed] = useState(false);
  useEffect(() => {
    if (checked.current || !connected || !githubThroughApp(connection) || !agents.data) return;
    checked.current = true;
    const granted = agents.data.filter(
      (agent) => agent.granted && agent.account_changed !== true && agent.grant?.reach !== undefined
    );
    if (granted.length === 0) return;
    void Promise.allSettled(
      granted.map((agent) =>
        rpc.workspaces.checkServiceGrant({
          workspaceId,
          agentId: agent.agent_id,
          service: connection.slug,
        })
      )
    ).then(async (results) => {
      if (results.some((result) => result.status === 'rejected')) setCheckFailed(true);
      await reload();
    });
  }, [agents.data, connected, connection, workspaceId, reload]);
  const { navigate } = useNavigate();
  const managed = useManagedAgents(serverId);
  /** What runs the agent ("Codex CLI"), from this Console or its server; null when neither says. */
  const runsOn = (agentId: string): string | null => {
    const remote = managed.data?.find((candidate) => candidate.agentId === agentId);
    const label = remote
      ? agentProviderLabel(remote.definition.provider)
      : agentProviderLabelFor(agentId, workspaceId);
    return label === agentProviderLabel(null) ? null : label;
  };
  const local = agentsStore.agentsInWorkspace(workspaceId);
  const canAdd = connected && offersAddAgent(connection) && agents.data != null;
  const [removingId, setRemovingId] = useState<string | null>(null);
  const [removal, setRemoval] = useState<Removal>(NO_REMOVAL);
  // What turning an agent off said is over once agents are being added
  // again (connecting or reconnecting opens that too), or that agent has the
  // service again.
  useEffect(() => {
    if (adding) setRemoval(NO_REMOVAL);
  }, [adding]);
  const removalShown =
    removal.error === null && usedBy.some((agent) => agent.agent_id === removal.agentId)
      ? NO_REMOVAL
      : removal;
  async function remove(agent: ConnectionAgent) {
    setRemovingId(agent.agent_id);
    setRemoval(NO_REMOVAL);
    try {
      const warning = await rpc.workspaces.removeServiceGrant({
        workspaceId,
        agentId: agent.agent_id,
        service: connection.slug,
      });
      setRemoval({ agentId: agent.agent_id, error: null, warning });
      await reload();
    } catch (cause) {
      setRemoval({
        agentId: agent.agent_id,
        error: failureText(cause, `Could not turn ${name} off for ${agent.name}.`),
        warning: null,
      });
    } finally {
      setRemovingId(null);
    }
  }

  return (
    <section className="flex flex-col gap-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-baseline gap-2">
          <h2 className="text-sm font-semibold text-foreground">Agents</h2>
          {agents.data && (
            <span className="text-xs text-foreground-muted">{agentsSummary(usedBy.length)}</span>
          )}
        </div>
        {canAdd && (
          <Button
            variant="outline"
            size="sm"
            aria-expanded={adding}
            onClick={() => onAddingChange(!adding)}
          >
            <Plus className="size-3.5" />
            Add agent
          </Button>
        )}
      </div>

      {agents.isPending && (
        <p className="flex items-center gap-2 text-sm">
          <Spinner /> Loading your agents…
        </p>
      )}
      {agents.isError && (
        <p role="alert" className="text-sm text-destructive">
          {failureText(agents.error, 'Could not load which of your agents use it.')}
        </p>
      )}
      {agents.data === null && (
        <p className="text-sm text-foreground-muted">{agentsUnlistedText(name)}</p>
      )}
      {agents.data && agents.data.length === 0 && (
        <p className="text-sm text-foreground-muted">{noAgentsText(name)}</p>
      )}
      {agents.data && agents.data.length > 0 && cards.length === 0 && (
        <p className="text-sm text-foreground-muted">None of your agents use {name} yet.</p>
      )}
      {fixBanner && (
        <Alert
          className="border-border *:[svg]:text-foreground-warning"
          data-testid="grants-fix-banner"
        >
          <TriangleAlert aria-hidden />
          <AlertTitle>{fixBanner}</AlertTitle>
          <AlertDescription>Use Fix access on each one.</AlertDescription>
        </Alert>
      )}
      {checkFailed && (
        <p role="status" className="text-xs text-foreground-muted">
          Couldn&apos;t check with GitHub just now. The cards show what Switch last checked.
        </p>
      )}
      {cards.length > 0 && (
        <div role="list" aria-label="Agents" className="grid grid-cols-2 gap-2.5">
          {cards.map((agent) => {
            const trouble = grantTrouble(agent, connection);
            const onFix = fixOf(agent, trouble);
            const withheld = trouble === null && agent.grant ? withheldNotes(agent.grant) : [];
            const link = agentLinkFor(agent.agent_id, local, managed.data);
            const body = (
              <>
                <span className="flex size-7 shrink-0 items-center justify-center">
                  <AgentAvatar
                    agentId={agent.agent_id}
                    name={agent.name}
                    iconUrl={iconFor(agent.agent_id)}
                    serverId={serverId}
                    size={26}
                  />
                </span>
                <span className="flex min-w-0 flex-col">
                  <span className="truncate text-sm font-medium text-foreground">{agent.name}</span>
                  <span className="truncate text-xs text-foreground-muted">
                    {[
                      runsOn(agent.agent_id),
                      githubThroughApp(connection) ? grantedRepositories(agent) : null,
                      grantedAccess(agent, connection.pass_through && !connection.grant_levels),
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </span>
                </span>
              </>
            );
            return (
              <div
                key={agent.agent_id}
                role="listitem"
                title={link.kind === 'elsewhere' ? link.title : undefined}
                className={cn(
                  'group relative flex flex-wrap items-center gap-x-3 gap-y-2 rounded-[10px] border border-border bg-[var(--surface-2)] py-3 pr-9 pl-3.5 transition-colors',
                  link.kind !== 'elsewhere' && 'hover:bg-[var(--fill)]'
                )}
              >
                {link.kind === 'elsewhere' ? (
                  body
                ) : (
                  <button
                    type="button"
                    title={`Open ${agent.name}'s Connectors`}
                    onClick={() => openAgentConnections(link, navigate, localAgentTabStore)}
                    className="focus-visible:ring-ring flex min-w-0 flex-1 cursor-pointer items-center gap-3 rounded-sm text-left focus-visible:ring-2 focus-visible:outline-none"
                  >
                    {/* Stretched over the card, so the whole card opens the agent while
                        the cross beside it keeps its own target. */}
                    <span aria-hidden className="absolute inset-0 rounded-[10px]" />
                    {body}
                  </button>
                )}
                {trouble && (
                  <div
                    className="relative z-10 flex basis-full items-center gap-2 pl-10"
                    data-testid={`connector-agent-warning-${agent.agent_id}`}
                  >
                    {trouble.tone === 'paused' ? (
                      <CirclePause
                        aria-hidden
                        className="size-3.5 shrink-0 text-foreground-muted"
                      />
                    ) : (
                      <TriangleAlert
                        aria-hidden
                        className="size-3.5 shrink-0 text-foreground-warning"
                      />
                    )}
                    <span className="min-w-0 flex-1 truncate text-xs text-foreground-muted">
                      {trouble.text}
                    </span>
                    {onFix && (
                      <Button size="xs" variant="outline" onClick={onFix}>
                        Fix access
                      </Button>
                    )}
                  </div>
                )}
                {withheld.map(({ short, text, link: page }) => (
                  <div
                    key={text}
                    className="relative z-10 flex basis-full items-center gap-2 pl-10"
                    data-testid={`connector-agent-withheld-${agent.agent_id}`}
                    title={text}
                  >
                    <Info aria-hidden className="size-3.5 shrink-0 text-foreground-muted" />
                    <span className="min-w-0 flex-1 truncate text-xs text-foreground-muted">
                      {short}
                    </span>
                    {page && (
                      <Button
                        size="xs"
                        variant="outline"
                        onClick={() => void openExternalUrl(page.url, 'Could not open GitHub')}
                      >
                        {page.label}
                      </Button>
                    )}
                  </div>
                ))}
                <button
                  type="button"
                  aria-label={`Turn ${name} off for ${agent.name}`}
                  title={`Turn ${name} off for ${agent.name}`}
                  disabled={removingId !== null}
                  onClick={() => void remove(agent)}
                  className="absolute top-1.5 right-1.5 z-10 flex size-5 cursor-pointer items-center justify-center rounded-md text-foreground-muted opacity-0 transition-opacity group-hover:opacity-100 hover:bg-[var(--fill-2)] hover:text-foreground focus-visible:opacity-100 disabled:cursor-wait"
                >
                  {removingId === agent.agent_id ? <Spinner /> : <X className="size-3.5" />}
                </button>
              </div>
            );
          })}
        </div>
      )}
      {staleNamed.length > 0 && (
        <p className="text-xs text-foreground-muted">
          {staleGrantsText(
            staleNamed.map((agent) => agent.name),
            name
          )}
        </p>
      )}
      {removalShown.error && (
        <p role="alert" className="text-xs text-destructive">
          Not turned off — {removalShown.error}
        </p>
      )}
      {removalShown.warning && (
        <p role="status" className="text-xs text-foreground-muted">
          {removalShown.warning}
        </p>
      )}

      {canAdd && adding && agents.data && (
        <AddAgentPanel
          serverId={serverId}
          workspaceId={workspaceId}
          connection={connection}
          agents={agents.data}
          iconFor={iconFor}
          notice={notice}
        />
      )}
      {!offersAddAgent(connection) && (
        <p className="text-xs text-foreground-muted">
          Turn it on for an agent from the agent&apos;s Connections.
        </p>
      )}
      {githubThroughApp(connection) && usedBy.length > 0 && (
        <p className="text-xs text-foreground-muted">
          Each agent has its own repositories and access, changed from its Connections.
        </p>
      )}
    </section>
  );
});

/**
 * Search the person's agents and turn the service on for one. An agent others
 * can address is offered with a note in place of what runs it, since whoever
 * addresses it would have it act as the person. For GitHub, choosing an
 * agent opens the repositories and access it gets, and it is added once at
 * least one repository is ticked.
 */
const AddAgentPanel = observer(function AddAgentPanel({
  serverId,
  workspaceId,
  connection,
  agents,
  iconFor,
  notice,
}: {
  serverId: string;
  workspaceId: string;
  connection: ConnectionCatalogEntry;
  agents: ConnectionAgent[];
  iconFor: (agentId: string) => string | null;
  notice: string | null;
}) {
  const name = connection.name;
  const isGitHub = githubThroughApp(connection);
  const reload = useReloadConnectors(workspaceId);
  const github = useGitHubConnection(workspaceId, isGitHub);
  const [choice, setChoice] = useState<GitHubGrantChoice | null>(null);
  const [picked, setPicked] = useState<ConnectionAgent | null>(null);
  useEffect(() => {
    if (isGitHub && choice === null && github.data) setChoice(emptyGitHubGrant(github.data));
  }, [isGitHub, choice, github.data]);
  const [filter, setFilter] = useState('');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [warning, setWarning] = useState<string | null>(null);
  const candidates = addableAgents(agents, filter);
  const query = filter.trim();
  const noAddable = noAddableAgentsText(agents, name, query);
  const reach = connectedGitHub(github.data);
  const resources = isGitHub ? (choice ? githubGrantResources(choice) : null) : {};
  const noRepositories = reach !== null && reach.installations.length === 0;

  async function add(agentId: string) {
    if (resources === null) return;
    setBusyId(agentId);
    setError(null);
    try {
      const result = await rpc.workspaces.setServiceGrant({
        workspaceId,
        agentId,
        service: connection.slug,
        access: isGitHub && choice ? choice.access : null,
        resources,
      });
      setWarning(result);
      setPicked(null);
      setChoice(github.data ? emptyGitHubGrant(github.data) : null);
      await reload();
    } catch (cause) {
      setError(failureText(cause, `Could not turn ${name} on for the agent.`));
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div className="flex flex-col gap-2 pt-1">
      {notice && (
        <p role="status" className="rounded-md border p-3 text-sm text-foreground-muted">
          {notice}
        </p>
      )}
      <p className="text-sm text-foreground-muted">
        {isGitHub
          ? 'Choose an agent, then the repositories it can use.'
          : addAgentIntro(connection)}
      </p>
      {isGitHub && github.isError && (
        <p role="alert" className="text-xs text-destructive">
          {failureText(github.error, 'Could not load your GitHub repositories.')}
        </p>
      )}
      {isGitHub && noRepositories && (
        <div className="flex items-center gap-3 rounded-lg border border-border p-3">
          <p className="flex-1 text-sm text-foreground-muted">{NO_REPOSITORIES_NOTE}</p>
          <Button
            size="sm"
            variant="outline"
            onClick={() => void rpc.switchServers.openGitHubInstallation(serverId)}
          >
            Install on GitHub <ExternalLink className="size-3.5" />
          </Button>
        </div>
      )}
      {isGitHub && picked && reach && choice && (
        <div className="flex flex-col gap-3 rounded-[10px] border border-border p-3.5">
          <div className="flex items-center gap-3">
            <AgentAvatar
              agentId={picked.agent_id}
              name={picked.name}
              iconUrl={iconFor(picked.agent_id)}
              serverId={serverId}
              size={22}
            />
            <span className="min-w-0 flex-1 truncate text-sm font-medium text-foreground">
              {picked.name}
            </span>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                setPicked(null);
                setChoice(github.data ? emptyGitHubGrant(github.data) : null);
              }}
            >
              Choose another
            </Button>
          </div>
          <GitHubGrantPicker
            github={reach}
            value={choice}
            readOnlyReason={connection.read_only_reason}
            label={`Repositories ${picked.name} can use`}
            onChange={setChoice}
          />
          <p className="text-xs text-foreground-muted">
            Missing one?{' '}
            <button
              type="button"
              className="cursor-pointer underline underline-offset-2"
              onClick={() => void rpc.switchServers.openGitHubInstallation(serverId)}
            >
              Manage on GitHub
            </button>
          </p>
          {error !== null && <p className="text-xs text-destructive">Not added — {error}</p>}
          <div className="flex justify-end">
            <Button
              size="sm"
              disabled={busyId !== null || resources === null}
              onClick={() => void add(picked.agent_id)}
            >
              {busyId !== null && <Spinner />}
              Add {picked.name}
            </Button>
          </div>
        </div>
      )}
      {!(isGitHub && picked) && (
        <>
          <InputGroup>
            <InputGroupAddon>
              <Search className="size-3.5 text-foreground-muted" />
            </InputGroupAddon>
            <InputGroupInput
              autoFocus
              placeholder="Search your agents…"
              aria-label="Search agents to add"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
            />
            {filter !== '' && (
              <InputGroupAddon align="inline-end">
                <InputGroupButton
                  size="icon-xs"
                  aria-label="Clear the search"
                  onClick={() => setFilter('')}
                >
                  <X className="size-3.5" />
                </InputGroupButton>
              </InputGroupAddon>
            )}
          </InputGroup>

          {error !== null && <p className="text-xs text-destructive">Not added — {error}</p>}
          {warning !== null && (
            <p role="status" className="text-xs text-foreground-muted">
              {warning}
            </p>
          )}

          {candidates.length === 0 ? (
            noAddable !== null && (
              <p className="px-1 py-2 text-sm text-foreground-muted">{noAddable}</p>
            )
          ) : (
            <div className="divide-y divide-border overflow-hidden rounded-[10px] border border-border">
              {candidates.map((agent) => {
                const busy = busyId === agent.agent_id;
                return (
                  <button
                    key={agent.agent_id}
                    type="button"
                    disabled={busyId !== null || (isGitHub && noRepositories)}
                    onClick={() => (isGitHub ? setPicked(agent) : void add(agent.agent_id))}
                    className={cn(
                      'flex w-full cursor-pointer items-center gap-3 bg-background px-3.5 py-2.5 text-left transition-colors hover:bg-[var(--fill)]',
                      busyId !== null && 'cursor-wait'
                    )}
                  >
                    <AgentAvatar
                      agentId={agent.agent_id}
                      name={agent.name}
                      iconUrl={iconFor(agent.agent_id)}
                      serverId={serverId}
                      size={22}
                    />
                    <span className="min-w-0 flex-1 truncate text-sm text-foreground">
                      {agent.name}
                    </span>
                    <span
                      className={cn(
                        'shrink-0 text-xs',
                        agent.addressing_open
                          ? 'text-amber-600 dark:text-amber-500'
                          : 'text-foreground-muted'
                      )}
                    >
                      {agent.addressing_open
                        ? OPEN_AGENT_NOTE
                        : agentProviderLabelFor(agent.agent_id, workspaceId)}
                    </span>
                    <span className="shrink-0 text-xs font-medium text-foreground">
                      {busy ? 'Adding…' : isGitHub ? 'Choose' : 'Add'}
                    </span>
                  </button>
                );
              })}
            </div>
          )}
        </>
      )}
    </div>
  );
});
