import { Plus } from "lucide-react";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useEffect, useRef, useState } from "react";
import AgentPicture from "../../components/AgentPicture";
import {
  type GitHubConnection,
  type GrantedAgent,
  type ServiceAgent,
  type ServiceConnection,
  type ServiceGrant,
  checkServiceGrant,
  removeServiceGrant,
  setServiceGrant,
  githubThroughApp,
} from "../../data/api";
import {
  GitHubGrantForm,
  REMOVED_NOTE,
  integrationIdentityNote,
  repositoryNames,
  sharesIntegrationIdentity,
  storedRepositoryNames,
} from "../agents/ServiceAccessSection";
import { grantLabel, openAgentNote } from "./connectorProfile";
import { accountChangedNote, FixAccessDialog, reachNames, ReachChip, RepositoryChips } from "./GrantReach";

function repositoryCount(grant: ServiceGrant): number {
  if (grant.reach) return grant.reach.repositories.length;
  const ids = grant.resources.repository_ids;
  return Array.isArray(ids) ? ids.length : 0;
}

/** A GitHub grant's repositories by name, where the viewer's own GitHub
 * reaches them all: someone else's agent's, or one the viewer can no longer
 * see, is counted instead of listed by number. */
function repositoryNamesIfKnown(
  github: GitHubConnection | null,
  grant: ServiceGrant,
  own: boolean,
): string[] | null {
  if (own) {
    const stored = storedRepositoryNames(grant);
    if (stored) return stored;
  }
  if (github?.status !== "connected") return null;
  const installation = github.installations.find((i) => i.id === grant.resources.installation_id);
  if (!installation) return null;
  const names = repositoryNames(github, grant);
  return names.length === repositoryCount(grant) &&
    names.every((name) => installation.repositories.some((r) => r.name === name))
    ? names
    : null;
}

/** The repositories a card shows, and which are missing: as Switch last
 * checked them where it keeps what was chosen, else as the viewer sees them. */
function cardRepositories(
  github: GitHubConnection | null,
  grant: ServiceGrant,
  own: boolean,
): { names: string[]; missing: Set<string> } | null {
  if (grant.reach) return reachNames(grant.reach);
  const names = repositoryNamesIfKnown(github, grant, own);
  return names ? { names, missing: new Set() } : null;
}

/** Whether the grant no longer reaches every repository it chose. */
function short(grant: ServiceGrant): boolean {
  return grant.reach !== null && grant.reach !== undefined && grant.reach.state !== "ok";
}

/** On a grant made through the GitHub App while GitHub is on a pasted token. */
export const DORMANT_NOTE =
  "Granted through the GitHub App, so it gives no access while GitHub is connected with a token. Sign in with the GitHub App again and it works again.";

/** The banner over the cards, for the viewer's own agents granted for another account. */
export function accountChangedBanner(service: string, names: string[]): string | null {
  if (names.length === 0) return null;
  const one = names.length === 1;
  const who = one ? names[0] : `${names.length} of your agents`;
  return `${who} ${one ? "was" : "were"} granted ${service} for another account than the one connected now, so ${one ? "it has" : "they have"} no ${service} access. Use Grant again on ${one ? "its card" : "their cards"} below.`;
}

/** The banner over the cards, for the viewer's own agents short of repositories. */
export function shortBanner(names: string[]): string | null {
  if (names.length === 0) return null;
  const who = names.length === 1 ? names[0] : `${names.length} of your agents`;
  return `${who} no longer ${names.length === 1 ? "reaches" : "reach"} every repository granted. Use Fix access on ${names.length === 1 ? "its card" : "their cards"} below.`;
}

/** What the agent list says of an agent that the connector's own lists don't. */
export interface AgentLook {
  /** What the agent is ("Codex CLI"). */
  type: string;
  iconUrl: string | null;
}

interface Entry {
  agentId: string;
  name: string;
  /** Someone else's agent, by its owner's name; null for the viewer's own. */
  ownerName: string | null;
  grant: ServiceGrant;
  addressingOpen: boolean;
}

/** The agents to draw: every one in the workspace for an admin, only their
 * own for anyone else. Someone else's is named by its owner, the only thing
 * an admin can act on: nobody grants on another person's connector. */
function entriesOf(
  own: ServiceAgent[],
  workspace: GrantedAgent[] | null,
  meId: string,
): Entry[] {
  if (workspace !== null)
    return workspace.map((agent) => ({
      agentId: agent.agent_id,
      name: agent.name,
      ownerName: agent.owner_id === meId ? null : agent.owner_name,
      grant: agent.grant,
      addressingOpen: agent.addressing_open,
    }));
  return own
    .filter((agent) => agent.grant !== null)
    .map((agent) => ({
      agentId: agent.agent_id,
      name: agent.name,
      ownerName: null,
      grant: agent.grant!,
      addressingOpen: agent.addressing_open,
    }));
}

function AgentCard({
  entry,
  agentType,
  iconUrl,
  thirdPartyAvatars,
  connection,
  github,
  busy,
  onManage,
  onRemove,
  onFix,
  onRegrant,
}: {
  entry: Entry;
  /** What the agent is ("Codex CLI"); null where the agent list didn't say. */
  agentType: string | null;
  iconUrl: string | null;
  thirdPartyAvatars: boolean | null;
  connection: ServiceConnection;
  github: GitHubConnection | null;
  busy: boolean;
  onManage: (() => void) | null;
  onRemove: (() => void) | null;
  /** Fix a grant short of repositories; null where the viewer can't. */
  onFix: (() => void) | null;
  /** Make a grant for another account again; null where the viewer can't. */
  onRegrant: (() => void) | null;
}) {
  const own = entry.ownerName === null;
  const accountChanged = entry.grant.account_changed;
  const repositories =
    githubThroughApp(connection) || (accountChanged && connection.slug === "github")
      ? cardRepositories(github, entry.grant, own)
      : null;
  const count = repositoryCount(entry.grant);
  // Only through the App: on a pasted token the grant gives no access at all.
  const shortOf = !accountChanged && short(entry.grant) && githubThroughApp(connection);
  const detail = [
    agentType,
    entry.ownerName,
    count === 0 ? null : count === 1 ? "1 repository" : `${count} repositories`,
    grantLabel(entry.grant, connection.pass_through),
  ].filter(Boolean);
  return (
    <Stack
      direction="row"
      spacing={1.5}
      sx={{
        position: "relative",
        alignItems: "flex-start",
        p: 1.5,
        border: "1px solid var(--sw-border)",
        borderRadius: "10px",
      }}
      data-testid={`connector-agent-${entry.agentId}`}
    >
      <Box aria-hidden sx={{ display: "inline-flex", flexShrink: 0 }}>
        <AgentPicture name={entry.name} iconUrl={iconUrl} size={36} thirdParty={thirdPartyAvatars} />
      </Box>
      <Box sx={{ flex: 1, minWidth: 0 }}>
        {/* Clear of the buttons, which the line below may run under. */}
        <Typography variant="body2" sx={{ fontWeight: 600, pr: (onManage ? 10 : 0) + (onRemove ? 10 : 0) }} noWrap title={entry.name}>
          {entry.name}
        </Typography>
        <Typography variant="body2" color="text.secondary" noWrap title={entry.grant.summary}>
          {detail.join(" · ")}
        </Typography>
        {repositories && repositories.names.length > 0 && (
          <Box data-testid={`connector-agent-repos-${entry.agentId}`}>
            <RepositoryChips names={repositories.names} missing={repositories.missing} />
          </Box>
        )}
        {accountChanged && (
          <Box sx={{ mt: 1 }} data-testid={`connector-agent-account-changed-${entry.agentId}`}>
            <Stack direction="row" spacing={1} sx={{ alignItems: "center", flexWrap: "wrap" }} useFlexGap>
              <Chip size="small" color="error" label="No access" />
              {onRegrant ? (
                <Button size="small" variant="outlined" color="warning" disabled={busy} onClick={onRegrant}>
                  Grant again
                </Button>
              ) : (
                <Typography variant="caption" color="text.secondary">
                  Only {entry.ownerName ?? "its owner"} can fix this.
                </Typography>
              )}
            </Stack>
            <Typography variant="caption" color="text.secondary" component="p" sx={{ mt: 0.5 }}>
              {accountChangedNote(connection.name)}
            </Typography>
          </Box>
        )}
        {!accountChanged && !githubThroughApp(connection) && connection.slug === "github" && entry.grant.reach && (
          <Alert severity="warning" sx={{ mt: 1 }} data-testid={`connector-agent-dormant-${entry.agentId}`}>
            {DORMANT_NOTE}
          </Alert>
        )}
        {shortOf && (
          <Stack direction="row" spacing={1} sx={{ mt: 1, alignItems: "center", flexWrap: "wrap" }} useFlexGap>
            <ReachChip reach={entry.grant.reach} />
            {onFix ? (
              <Button size="small" variant="outlined" color="warning" disabled={busy} onClick={onFix}>
                Fix access
              </Button>
            ) : (
              <Typography variant="caption" color="text.secondary">
                Only {entry.ownerName ?? "its owner"} can fix this.
              </Typography>
            )}
          </Stack>
        )}
        {entry.addressingOpen && (
          <Typography variant="caption" color="text.secondary" component="p">
            {openAgentNote(entry.ownerName)}
          </Typography>
        )}
      </Box>
      <Stack direction="row" spacing={0.5} sx={{ position: "absolute", top: 6, right: 28 }}>
        {onManage && (
          <Button size="small" disabled={busy} onClick={onManage}>
            Manage
          </Button>
        )}
        {onRemove && (
          <Button size="small" color="error" disabled={busy} onClick={onRemove}>
            Remove
          </Button>
        )}
      </Stack>
    </Stack>
  );
}

/**
 * The agents using a connector here: a card each, and "Add agent" for the
 * viewer's own. A connector whose agents use their owner's own token is on
 * or off for an agent; GitHub's grant names repositories, from its picker.
 * What else a grant may narrow, its tools, is not offered here yet.
 */
export default function ConnectorAgents({
  connection,
  own,
  workspace,
  agentLooks,
  thirdPartyAvatars,
  meId,
  workspaceName,
  github,
  githubError,
  onReconnect,
  onRefresh,
  onChanged,
}: {
  connection: ServiceConnection;
  own: ServiceAgent[];
  /** Every agent granted it in the workspace, for an admin; null for anyone else. */
  workspace: GrantedAgent[] | null;
  /** Each agent's type and picture, by its id. */
  agentLooks: ReadonlyMap<string, AgentLook>;
  /** Whether the server allows generated avatars; null until it has said. */
  thirdPartyAvatars: boolean | null;
  meId: string;
  workspaceName: string;
  github: GitHubConnection | null;
  githubError: string | null;
  /** Sign in to the connector again; null where that isn't done from here. */
  onReconnect: (() => void) | null;
  /** Read the page again, keeping what it says. */
  onRefresh: () => void;
  onChanged: (notice: string | null) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [chosen, setChosen] = useState<ServiceAgent | null>(null);
  const [managing, setManaging] = useState<Entry | null>(null);
  const [fixing, setFixing] = useState<Entry | null>(null);
  const [bannerClosed, setBannerClosed] = useState(false);
  const isGitHub = githubThroughApp(connection);
  const entries = entriesOf(own, workspace, meId);
  const banner = isGitHub
    ? shortBanner(
        entries
          .filter((entry) => entry.ownerName === null && !entry.grant.account_changed && short(entry.grant))
          .map((entry) => entry.name),
      )
    : null;
  // Not closable: it stands until each of these is granted again.
  const accountBanner = accountChangedBanner(
    connection.name,
    entries.filter((entry) => entry.ownerName === null && entry.grant.account_changed).map((entry) => entry.name),
  );
  const addable = own.filter((agent) => !agent.granted && agent.grantable);
  const usable =
    connection.status === "active" &&
    connection.workspace_enabled &&
    connection.unavailable_reason === null;
  // The viewer's own GitHub grants are checked with GitHub once as the page
  // opens, so a repository taken off the App since shows here before an
  // agent next asks for a token. Switch asks GitHub at most every 30 seconds.
  const checked = useRef(false);
  useEffect(() => {
    if (checked.current || !isGitHub || !usable) return;
    const mine = entries.filter((entry) => entry.ownerName === null && entry.grant.reach);
    if (mine.length === 0) return;
    checked.current = true;
    void Promise.allSettled(mine.map((entry) => checkServiceGrant(entry.agentId, connection.slug))).then(
      (results) => {
        // The cards keep what was last checked; one that couldn't be
        // checked now is said in the console, and Fix access says why.
        for (const result of results)
          if (result.status === "rejected") console.warn("Checking a GitHub grant failed:", result.reason);
        const seen = (grant: ServiceGrant) => JSON.stringify(grant.reach?.repositories);
        const changed = results.some(
          (result, i) => result.status === "fulfilled" && seen(result.value.grant) !== seen(mine[i]!.grant),
        );
        if (changed) onRefresh();
      },
    );
  }, [entries, isGitHub, usable, connection.slug, onRefresh]);

  const act = async (run: () => Promise<{ warning: string | null }>, after: string | null) => {
    setBusy(true);
    setError(null);
    try {
      const { warning } = await run();
      setAdding(false);
      setChosen(null);
      setManaging(null);
      onChanged([warning, after].filter(Boolean).join(" ") || null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const picture = (agent: ServiceAgent, size: number) => (
    <Box aria-hidden sx={{ display: "inline-flex", flexShrink: 0 }}>
      <AgentPicture
        name={agent.name}
        iconUrl={agentLooks.get(agent.agent_id)?.iconUrl ?? null}
        size={size}
        thirdParty={thirdPartyAvatars}
      />
    </Box>
  );

  const grantGitHub = (agentId: string) => (access: "read" | "write", resources: Record<string, unknown>) =>
    void act(() => setServiceGrant(agentId, "github", { access, resources }), null);

  return (
    <Stack spacing={1.5} component="section" aria-label="Agents">
      <Stack direction="row" spacing={1} sx={{ alignItems: "baseline" }}>
        <Typography variant="h6">Agents</Typography>
        <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
          {entries.length === 1 ? "1 agent" : `${entries.length} agents`}
        </Typography>
        {usable && addable.length > 0 && (
          <Button variant="outlined" size="small" startIcon={<Plus size="1em" />} onClick={() => setAdding(true)}>
            Add agent
          </Button>
        )}
      </Stack>
      {accountBanner && (
        <Alert severity="warning" data-testid="grants-account-changed-banner">
          {accountBanner}
        </Alert>
      )}
      {banner && !bannerClosed && (
        <Alert severity="warning" onClose={() => setBannerClosed(true)} data-testid="grants-short-banner">
          {banner}
        </Alert>
      )}
      {error && (
        <Alert severity="error" onClose={() => setError(null)}>
          {error}
        </Alert>
      )}
      {entries.length === 0 ? (
        <Typography variant="body2" color="text.secondary">
          {workspace !== null
            ? `No agent in ${workspaceName} uses ${connection.name} yet.`
            : `None of your agents uses ${connection.name} yet.`}
        </Typography>
      ) : (
        <Box
          sx={{
            display: "grid",
            gap: 1.5,
            gridTemplateColumns: { xs: "minmax(0, 1fr)", lg: "repeat(2, minmax(0, 1fr))" },
          }}
        >
          {entries.map((entry) => (
            <AgentCard
              key={entry.agentId}
              entry={entry}
              agentType={agentLooks.get(entry.agentId)?.type ?? null}
              iconUrl={agentLooks.get(entry.agentId)?.iconUrl ?? null}
              thirdPartyAvatars={thirdPartyAvatars}
              connection={connection}
              github={github}
              busy={busy}
              onManage={entry.ownerName === null && isGitHub && usable ? () => setManaging(entry) : null}
              onRemove={
                entry.ownerName === null
                  ? () => void act(() => removeServiceGrant(entry.agentId, connection.slug), REMOVED_NOTE)
                  : null
              }
              onFix={entry.ownerName === null && isGitHub ? () => setFixing(entry) : null}
              onRegrant={
                entry.ownerName !== null || !usable
                  ? null
                  : isGitHub
                    ? () => setManaging(entry)
                    : () =>
                        void act(
                          () => setServiceGrant(entry.agentId, connection.slug, { access: null, resources: {} }),
                          null,
                        )
              }
            />
          ))}
        </Box>
      )}

      <Dialog open={adding} onClose={busy ? undefined : () => setAdding(false)} maxWidth="sm" fullWidth>
        <DialogTitle>Add an agent to {connection.name}</DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ pt: 1 }}>
            <Autocomplete
              options={addable}
              getOptionLabel={(agent) => agent.name}
              value={chosen}
              onChange={(_, agent) => setChosen(agent)}
              renderOption={({ key, ...props }, agent) => (
                <Box component="li" key={key} {...props} sx={{ gap: 1.5 }}>
                  {picture(agent, 24)}
                  {agent.name}
                </Box>
              )}
              renderInput={(params) => (
                <TextField
                  {...params}
                  label="Your agent"
                  slotProps={{
                    input: {
                      ...params.InputProps,
                      startAdornment: chosen ? <Box sx={{ ml: 0.5, display: "inline-flex" }}>{picture(chosen, 24)}</Box> : undefined,
                    },
                  }}
                />
              )}
            />
            {chosen?.addressing_open && <Alert severity="warning">{openAgentNote(null)}</Alert>}
            {!isGitHub && (
              <Typography variant="body2" color="text.secondary">
                {sharesIntegrationIdentity(connection)
                  ? integrationIdentityNote(connection.name)
                  : `It acts as you at ${connection.name}, with what you allowed when you connected it.`}
              </Typography>
            )}
            {isGitHub && chosen && (
              <GitHubGrantForm
                key={chosen.agent_id}
                github={github}
                githubError={githubError}
                agentName={chosen.name}
                current={null}
                readOnlyReason={connection.read_only_reason}
                busy={busy}
                onCancel={null}
                onSave={grantGitHub(chosen.agent_id)}
              />
            )}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setAdding(false)} disabled={busy}>
            Cancel
          </Button>
          {!isGitHub && (
            <Button
              variant="contained"
              disabled={busy || chosen === null}
              onClick={() =>
                chosen &&
                void act(() => setServiceGrant(chosen.agent_id, connection.slug, { access: null, resources: {} }), null)
              }
            >
              Add
            </Button>
          )}
        </DialogActions>
      </Dialog>

      {fixing && (
        <FixAccessDialog
          agentId={fixing.agentId}
          agentName={fixing.name}
          grant={fixing.grant}
          onReconnect={onReconnect}
          onClose={() => setFixing(null)}
          onChanged={onRefresh}
        />
      )}

      {managing && (
        <Dialog open onClose={busy ? undefined : () => setManaging(null)} maxWidth="sm" fullWidth>
          <DialogTitle>{managing.name}&apos;s GitHub access</DialogTitle>
          <DialogContent>
            <Box sx={{ pt: 1 }}>
              <GitHubGrantForm
                github={github}
                githubError={githubError}
                agentName={managing.name}
                current={managing.grant}
                readOnlyReason={connection.read_only_reason}
                busy={busy}
                onCancel={() => setManaging(null)}
                onSave={grantGitHub(managing.agentId)}
              />
            </Box>
          </DialogContent>
        </Dialog>
      )}
    </Stack>
  );
}
