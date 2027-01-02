import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { withheldNotes } from "@switch-console/chat-ui/model/service-grants";
import { AlertDescription, AlertTitle, Alert as ConsoleAlert } from "@switch-console/chat-ui/primitives/alert";
import { ExternalLink, Info, Plus, TriangleAlert } from "lucide-react";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Link,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useEffect, useRef, useState } from "react";
import AgentPicture from "../../components/AgentPicture";
import RowActionsMenu from "../../components/RowActionsMenu";
import type {
  GitHubConnection,
  GrantReach,
  GrantedAgent,
  ServiceAgent,
  ServiceConnection,
  ServiceGrant,
} from "@switch-console/switch-client/contracts/connectors";
import { connectorsClient } from "../../data/clients";
import {
  GitHubGrantForm,
  REMOVED_NOTE,
  integrationIdentityNote,
  repositoryNames,
  sharesIntegrationIdentity,
  storedRepositoryNames,
} from "../agents/ServiceAccessSection";
import { grantLabel, openAgentNote } from "./connectorProfile";
import {
  AccountChangedDialog,
  FixAccessDialog,
  type GrantTone,
  GrantStatus,
  reachNames,
  RepositoryChips,
} from "./GrantReach";
import { githubThroughApp } from "@switch-console/switch-client/contracts/connectors";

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

/** A card's status line, for a grant short of what its owner chose; null for one that is fine. */
export function cardWarning(
  grant: ServiceGrant,
  connection: Pick<ServiceConnection, "name" | "slug" | "method" | "pass_through" | "status" | "app_source">,
): { text: string; tone: GrantTone; fixable: boolean } | null {
  // A sign-in that needs mending: the page's own warning says to reconnect, which comes first.
  if (connection.status !== "active" && connection.status !== "not_connected") return null;
  if (grant.account_changed)
    return { text: `No access · granted as another ${connection.name} account`, tone: "warning", fixable: true };
  if (connection.slug !== "github" || !grant.reach) return null;
  // Granted through the App, while GitHub is on a pasted token: the page's
  // own header offers the way back, so the card has nothing to fix.
  if (!githubThroughApp(connection)) return { text: "Paused while GitHub is on a token", tone: "paused", fixable: false };
  return reachWarning(grant.reach);
}

/** The status line for a GitHub grant's repositories as Switch last checked
 * them; null for one that reaches every repository it chose. */
export function reachWarning(reach: GrantReach): { text: string; tone: GrantTone; fixable: boolean } | null {
  if (reach.state === "partial") {
    const reached = reach.repositories.filter((r) => r.state === "ok").length;
    return { text: `Partial access · ${reached} of ${reach.repositories.length} repositories`, tone: "warning", fixable: true };
  }
  if (reach.state === "no_access") return { text: "No access", tone: "warning", fixable: true };
  return null;
}

/** The one banner over the cards, for the viewer's own agents whose grants need fixing. */
export function fixBanner(service: string, names: string[]): string | null {
  if (names.length === 0) return null;
  return names.length === 1
    ? `${names[0]} can't reach everything it was granted on ${service}.`
    : `${names.length} of your agents can't reach everything they were granted on ${service}.`;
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
  /** Fix the grant: short of repositories, or made for another account; null where the viewer can't. */
  onFix: (() => void) | null;
}) {
  const own = entry.ownerName === null;
  const accountChanged = entry.grant.account_changed;
  const repositories =
    githubThroughApp(connection) || (accountChanged && connection.slug === "github")
      ? cardRepositories(github, entry.grant, own)
      : null;
  const count = repositoryCount(entry.grant);
  // Only through the App: on a pasted token the grant gives no access at all.
  const warning = cardWarning(entry.grant, connection);
  // Only a card with something to fix changes: Fix access takes the corner and
  // Manage and Remove move into its menu. Every other card keeps its buttons.
  const fixing = Boolean(warning?.fixable && onFix);
  // The menu's items can't be greyed without a reason, so the reason is the save under way.
  const busyReason = busy ? "Saving a change…" : null;
  const detail = [
    agentType,
    entry.ownerName,
    count === 0 ? null : count === 1 ? "1 repository" : `${count} repositories`,
    warning?.tone === "paused" ? null : grantLabel(entry.grant, connection.pass_through && !connection.grant_levels),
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
        <Typography
          variant="body2"
          sx={{
            fontWeight: 600,
            pr: fixing ? 14 + (onManage || onRemove ? 5 : 0) : (onManage ? 10 : 0) + (onRemove ? 10 : 0),
          }}
          noWrap
          title={entry.name}
        >
          {entry.name}
        </Typography>
        <Typography variant="body2" noWrap title={entry.grant.summary} sx={{ color: "text.secondary" }}>
          {detail.join(" · ")}
        </Typography>
        {repositories && repositories.names.length > 0 && (
          <Box data-testid={`connector-agent-repos-${entry.agentId}`}>
            <RepositoryChips names={repositories.names} missing={repositories.missing} />
          </Box>
        )}
        {warning && (
          <Box sx={{ mt: 1 }} data-testid={`connector-agent-warning-${entry.agentId}`}>
            <GrantStatus
              tone={warning.tone}
              text={warning.fixable && !onFix && entry.ownerName ? `${warning.text} · ${entry.ownerName} can fix this` : warning.text}
            />
          </Box>
        )}
        {!warning &&
          !accountChanged &&
          withheldNotes(entry.grant).map((note) => (
            <Stack
              key={note.text}
              direction="row"
              spacing={0.75}
              sx={{ mt: 1, alignItems: "center" }}
              title={note.text}
              data-testid={`connector-agent-withheld-${entry.agentId}`}
            >
              <Box component="span" aria-hidden sx={{ display: "inline-flex", color: "text.secondary" }}>
                <Info size={14} />
              </Box>
              <Typography variant="caption" noWrap sx={{ flex: 1, minWidth: 0, color: "text.secondary" }}>
                {note.short}
              </Typography>
              {note.link && (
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
              )}
            </Stack>
          ))}
        {entry.addressingOpen && (
          <Typography variant="caption" component="p" sx={{ color: "text.secondary" }}>
            {openAgentNote(entry.ownerName)}
          </Typography>
        )}
      </Box>
      {fixing && onFix ? (
        <Stack direction="row" spacing={0.5} sx={{ position: "absolute", top: 10, right: 8, alignItems: "center" }}>
          <Button size="small" variant="outlined" disabled={busy} onClick={onFix}>
            Fix access
          </Button>
          {(onManage || onRemove) && (
            <RowActionsMenu
              label={`${entry.name} actions`}
              tabIndex={0}
              actions={[
                ...(onManage ? [{ label: "Manage", onClick: onManage, disabledReason: busyReason }] : []),
                ...(onRemove ? [{ label: "Remove", onClick: onRemove, destructive: true, disabledReason: busyReason }] : []),
              ]}
            />
          )}
        </Stack>
      ) : (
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
      )}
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
  askToAdd,
  onAsked,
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
  /** Open Add agent once, as the page arrives just connected; nothing opens with no agent to add. */
  askToAdd: boolean;
  onAsked: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [chosen, setChosen] = useState<ServiceAgent | null>(null);
  const [managing, setManaging] = useState<Entry | null>(null);
  const [fixing, setFixing] = useState<Entry | null>(null);
  const [regranting, setRegranting] = useState<Entry | null>(null);
  const isGitHub = githubThroughApp(connection);
  const entries = entriesOf(own, workspace, meId);
  const usable =
    connection.status === "active" &&
    connection.workspace_enabled &&
    connection.unavailable_reason === null;
  // Fixing a grant: the viewer's own agent's only. A grant made as another
  // account is granted again, which needs the connector usable here; one
  // short of repositories is fixed on GitHub, through the App.
  const fixOf = (entry: Entry): (() => void) | null => {
    if (entry.ownerName !== null || !cardWarning(entry.grant, connection)?.fixable) return null;
    if (entry.grant.account_changed) return usable ? () => setRegranting(entry) : null;
    return isGitHub ? () => setFixing(entry) : null;
  };
  // One notice, not closable: it stands until every grant it counts is fixed,
  // and counts only grants whose card offers Fix access.
  const banner = fixBanner(
    connection.name,
    entries.filter((entry) => fixOf(entry) !== null).map((entry) => entry.name),
  );
  const addable = own.filter((agent) => !agent.granted && agent.grantable);
  // Waits for the page to read the connection as usable: connecting here reads it again after.
  useEffect(() => {
    if (!askToAdd || !usable) return;
    onAsked();
    if (addable.length > 0) setAdding(true);
  }, [askToAdd, onAsked, usable, addable.length]);
  // The viewer's own GitHub grants are checked with GitHub once as the page
  // opens, so a repository taken off the App since shows here before an
  // agent next asks for a token. Switch asks GitHub at most every 30 seconds.
  const checked = useRef(false);
  useEffect(() => {
    if (checked.current || !isGitHub || !usable) return;
    const mine = entries.filter((entry) => entry.ownerName === null && entry.grant.reach);
    if (mine.length === 0) return;
    checked.current = true;
    void Promise.allSettled(mine.map((entry) => connectorsClient.checkServiceGrant(entry.agentId, connection.slug))).then(
      (results) => {
        // The cards keep what was last checked, and the page says that is
        // what they show; Fix access checks again and says why it couldn't.
        const failed = results.filter((result) => result.status === "rejected");
        for (const result of failed) console.warn("Checking a GitHub grant failed:", result.reason);
        if (failed.length > 0)
          setError("Couldn't check with GitHub just now. The cards show what Switch last checked.");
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
      setRegranting(null);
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
    void act(() => connectorsClient.setServiceGrant(agentId, "github", { access, resources }), null);

  return (
    <Stack spacing={1.5} component="section" aria-label="Agents">
      <Stack direction="row" spacing={1} sx={{ alignItems: "baseline" }}>
        <Typography variant="h6" component="h2">Agents</Typography>
        <Typography variant="body2" sx={{ color: "text.secondary", flex: 1 }}>
          {entries.length === 1 ? "1 agent" : `${entries.length} agents`}
        </Typography>
        {usable && addable.length > 0 && (
          <Button variant="outlined" size="small" startIcon={<Plus size="1em" />} onClick={() => setAdding(true)}>
            Add agent
          </Button>
        )}
      </Stack>
      {banner && (
        <div className={SHARED_UI_CLASS} data-testid="grants-fix-banner">
          <ConsoleAlert className="border-border *:[svg]:text-foreground-warning">
            <TriangleAlert aria-hidden />
            <AlertTitle>{banner}</AlertTitle>
            <AlertDescription>Use Fix access on each one.</AlertDescription>
          </ConsoleAlert>
        </div>
      )}
      {error && (
        <Alert severity="error" onClose={() => setError(null)}>
          {error}
        </Alert>
      )}
      {entries.length === 0 ? (
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          {workspace !== null
            ? `No agent in ${workspaceName} uses ${connection.name} yet.`
            : `None of your agents uses ${connection.name} yet.`}
        </Typography>
      ) : (
        <Box
          sx={{
            display: "grid",
            gap: 1.5,
            gridTemplateColumns: { xs: "minmax(0, 1fr)", md: "repeat(2, minmax(0, 1fr))" },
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
                  ? () => void act(() => connectorsClient.removeServiceGrant(entry.agentId, connection.slug), REMOVED_NOTE)
                  : null
              }
              onFix={fixOf(entry)}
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
                    ...params.slotProps,
                    input: {
                      ...params.slotProps.input,
                      startAdornment: chosen ? <Box sx={{ ml: 0.5, display: "inline-flex" }}>{picture(chosen, 24)}</Box> : undefined,
                    },
                  }}
                />
              )}
            />
            {chosen?.addressing_open && <Alert severity="warning">{openAgentNote(null)}</Alert>}
            {!isGitHub && (
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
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
                void act(() => connectorsClient.setServiceGrant(chosen.agent_id, connection.slug, { access: null, resources: {} }), null)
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

      {regranting && (
        <AccountChangedDialog
          agentName={regranting.name}
          service={connection.name}
          login={connection.external_identity}
          busy={busy}
          onReconnect={
            onReconnect &&
            (() => {
              setRegranting(null);
              onReconnect();
            })
          }
          regrantLabel={isGitHub ? "Choose repositories" : "Grant again"}
          onRegrant={() => {
            if (isGitHub) {
              setManaging(regranting);
              setRegranting(null);
            } else
              void act(
                () => connectorsClient.setServiceGrant(regranting.agentId, connection.slug, { access: null, resources: {} }),
                null,
              );
          }}
          onRemove={() => void act(() => connectorsClient.removeServiceGrant(regranting.agentId, connection.slug), REMOVED_NOTE)}
          onClose={() => setRegranting(null)}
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
