import { randomUUID } from 'node:crypto';
import {
  agentAvatarUrlForNewAgent,
  isThirdPartyAvatarUrl,
} from '@switch-console/chat-ui/model/agent-avatar';
import type { PluginFs, RepoAgentAttributes } from '@switch-console/core/agents/plugins';
import { eq } from 'drizzle-orm';
import { locationManager } from '@main/core/locations/location-manager';
import { checkIsValidDirectory } from '@main/core/locations/path-utils';
import { ensureLocation, getLocationByHostDir } from '@main/core/locations/store';
import { getPlugin } from '@main/core/providers/plugin-registry';
import { autoSessionWatcher } from '@main/core/switch-rooms/auto-session-watcher';
import { type AvatarSettings, fetchAvatarSettings } from '@main/core/switch-servers/gateway-client';
import { serverKindById } from '@main/core/switch-servers/server-kind';
import { getServer } from '@main/core/switch-servers/servers-store';
import { agentTypeOf } from '@main/core/telemetry/agent-type';
import type { TelemetryAgentCreateFailure } from '@main/core/telemetry/events';
import { entryPointOf } from '@main/core/telemetry/narrow';
import { trackEventAt } from '@main/core/telemetry/telemetry-service';
import { withWorkspaceSession } from '@main/core/workspaces/workspace-session';
import { requireWorkspaceForServer } from '@main/core/workspaces/workspaces-store';
import { db } from '@main/db/client';
import { agents as agentsTable } from '@main/db/schema';
import { log } from '@main/lib/logger';
import type { AgentProviderConfig } from '@shared/core/agents/agent-provider-config';
import { AGENT_NAME_PATTERN } from '@shared/core/agents/agent-slug';
import type { Agent } from '@shared/core/agents/agents';
import type { AgentProviderId } from '@shared/core/providers/agent-provider-registry';
import {
  isAbsoluteRemoteDir,
  isUsableRemoteDir,
  normalizeRemoteDir,
  type RemoteDirInspection,
} from '@shared/core/remote-hosts/remote-dir';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import type { UiEntryPoint } from '@shared/core/telemetry/reporting';
import type { Workspace } from '@shared/core/workspaces/workspaces';
import { basenameFromAnyPath } from '@shared/path-name';
import { writeAgentConfigFile } from './agent-config-file';
import type { AgentTemplateOrigin } from './agent-config-file';
import {
  credentialsFileRefusal,
  foreignCredentialsOwner,
  sameEndpointAgentId,
} from './agent-credentials-slot';
import { agentEvents } from './agent-events';
import { agentNameTaken } from './agent-name-taken';
import { resolveWorkdirFsFor } from './agent-workdir-fs';
import { createAgent } from './createAgent';
import { acknowledgeDefinition } from './import-agent-config';
import { knownAgentTypeForProvider } from './known-agent-type';
import { registerAgentIdentity } from './register-agent-identity';
import { inspectRemoteDir } from './remote-dir';
import { writeNeutralAgentSettingsFs } from './write-switch-settings';

export type AddAgentParams = {
  id?: string;
  /** Where the agent runs: an `~/.ssh/config` Host alias, or null for this machine. */
  sshHost: string | null;
  /** The working directory (local absolute path, or the repo dir on the host). */
  dir: string;
  /** Display name for the location row when it is created (defaults to the dir basename). */
  locationName?: string;
  /** The agent's name — filesystem-safe; also its provider definition stem and
   * the `--agent <name>` value. */
  name: string;
  providerId: AgentProviderId;
  /** The registered Switch server to mint the identity on. */
  serverId: string;
  description: string;
  /** The human label chat platforms render the agent under. Null means it is
   * shown under `name` instead — `name` stays the routing key either way. */
  displayName: string | null;
  /** The icon picked in the create form. Null means the form offered no
   * choice, and the agent is registered with the avatar its name generates. */
  iconUrl: string | null;
  autoApprove: boolean;
  autoMode: boolean;
  /** The agent's system prompt, provider-agnostic. Rendered into whatever the
   * provider reads — a Claude Code subagent body, Codex's developer
   * instructions. Empty for an agent with none. */
  instructions: string;
  /** Provider-specific definition attributes (model, effort, tools, …), keyed
   * by the provider's attribute fields. `name`/`description` are set from the
   * params above, and the system prompt is `instructions`. */
  definitionAttributes: RepoAgentAttributes;
  /** Per-agent provider config folded into the agent's launch (Codex model /
   * effort / instructions). Distinct from `definitionAttributes`, which is the
   * repo-agent definition surface Codex does not use. */
  providerConfig?: AgentProviderConfig | null;
  /** Which control the user opened the add-agent form from, for reporting. */
  entryPoint: UiEntryPoint;
  /** The template the agent is created from, if any. Recorded so the agent's
   * settings page can offer the template's current instructions later. */
  templateOrigin?: AgentTemplateOrigin | null;
};

export type AddAgentResult =
  | { kind: 'created'; agent: Agent }
  | { kind: 'unauthenticated' }
  | { kind: 'name-conflict' }
  | { kind: 'credentials-conflict'; endpoint: string }
  | { kind: 'already-configured' }
  | { kind: 'invalid-name'; message: string }
  /** The remote working directory cannot be used — `inspection.status` says
   * which way. Reported before anything is minted, so no Switch-side agent is
   * left behind (CHOO-1416). */
  | { kind: 'directory-unusable'; sshHost: string; inspection: RemoteDirInspection }
  | { kind: 'error'; message: string };

/** The result's discriminant as a reportable code. Never its message. */
const ADD_AGENT_FAILURE_REASON: Record<
  Exclude<AddAgentResult['kind'], 'created'>,
  TelemetryAgentCreateFailure
> = {
  unauthenticated: 'unauthenticated',
  'name-conflict': 'name_conflict',
  'credentials-conflict': 'credentials_conflict',
  'already-configured': 'already_configured',
  'invalid-name': 'invalid_name',
  'directory-unusable': 'directory_unusable',
  error: 'error',
};

/**
 * Report a creation that did not happen.
 *
 * Reported here rather than from the `agent:created` hook, which by definition
 * only fires when one succeeded. The location is read from the parameters, not
 * the database: no row exists to look it up from, and the parameters are what
 * the user asked for.
 */
function reportCreateFailure(params: AddAgentParams, reason: TelemetryAgentCreateFailure): void {
  const at = Date.now();
  void serverKindById(params.serverId).then((server_kind) =>
    trackEventAt(
      'agent_created',
      {
        agent_type: agentTypeOf(params.providerId),
        location: params.sshHost === null ? 'local' : 'remote',
        outcome: 'failure',
        failure_reason: reason,
        entry_point: entryPointOf(params.entryPoint),
        server_kind,
      },
      at,
      { serverId: params.serverId }
    )
  );
}

/** The same, wrapped around a failing return so it can stay an expression. */
function reportFailedCreate(params: AddAgentParams, result: AddAgentResult): AddAgentResult {
  if (result.kind === 'created') return result;
  reportCreateFailure(params, ADD_AGENT_FAILURE_REASON[result.kind]);
  return result;
}

/**
 * Add a new agent to a location: mint its Switch identity on the gateway, write
 * its config file (`.switch/config/<name>.json`) and its per-agent Switch
 * credentials (`.switch/agents/<name>.json`), both keyed by name, then create the
 * agent row. Every Switch Console-managed agent is a flat, named agent — for a
 * provider that supports definitions each session runs as `<name>` with its own
 * identity; there is no "main" agent and no parent (CHOO-1440).
 *
 * Works for local and remote (SSH) run locations. The minted API token is
 * written to disk and never returned. A recoverable gateway failure is mapped to
 * a typed result the modal can act on; a filesystem failure after registration
 * throws (leaving the gateway agent, as the pre-existing provision path did).
 */
export async function addAgent(input: AddAgentParams): Promise<AddAgentResult> {
  // Canonicalized once here so nothing downstream keys off a different spelling
  // of the same directory.
  const params: AddAgentParams =
    input.sshHost !== null && isAbsoluteRemoteDir(input.dir)
      ? { ...input, dir: normalizeRemoteDir(input.dir) }
      : input;
  try {
    return await runAddAgent(params);
  } catch (error) {
    // The half of the failures that are not a typed return, and the half worth
    // watching most: everything past the identity mint signals failure by
    // throwing, and those are the attempts that leave an agent registered on the
    // gateway with nothing here pointing at it. `error` is the only honest code
    // — these are not a named union, and their messages carry paths.
    reportCreateFailure(params, 'error');
    throw error;
  }
}

export type NewAgentChecks =
  | {
      kind: 'ok';
      server: SwitchServer;
      workspace: Workspace;
      /** The Switch agent a same-server credentials file here already names, known to this install. */
      slotAgentId: string | null;
    }
  | Exclude<AddAgentResult, { kind: 'created' }>;

/**
 * Everything checked before an agent's identity is minted, so a refusal leaves
 * nothing behind on the server. Shared by the Console-run and the managed
 * create paths: a managed agent can be brought back to this Console later, into
 * the same directory and credentials slot.
 */
export async function checkNewAgent(params: AddAgentParams): Promise<NewAgentChecks> {
  if (
    typeof params.name !== 'string' ||
    !AGENT_NAME_PATTERN.test(params.name) ||
    params.name.includes('..')
  ) {
    return {
      kind: 'invalid-name',
      message: `The name ${params.name} is not a valid agent name.`,
    };
  }
  if (params.sshHost === null && !checkIsValidDirectory(params.dir)) {
    return {
      kind: 'error',
      message: `Invalid directory: ${params.dir}`,
    };
  }
  // The one case the probe below cannot be asked about: a relative path has no
  // meaning until a session picks a starting directory, so there is nothing on
  // the host to inspect.
  if (params.sshHost !== null && !isAbsoluteRemoteDir(params.dir)) {
    return {
      kind: 'directory-unusable',
      sshHost: params.sshHost,
      inspection: { dir: params.dir, status: 'relative' },
    };
  }

  const server = await getServer(params.serverId);
  if (!server) {
    return {
      kind: 'error',
      message: `No Switch server with id ${params.serverId}`,
    };
  }
  const targetWorkspace = await requireWorkspaceForServer(params.serverId);

  // Before minting an identity: the gateway's uniqueness check is scoped to the
  // Switch server, so it cannot see a name already taken in this directory. Two
  // same-named agents here would share one `.switch/agents/<name>.json`.
  const existingLocation = await getLocationByHostDir(params.sshHost, params.dir);
  if (existingLocation && (await agentNameTaken(existingLocation.id, params.name, null))) {
    return { kind: 'name-conflict' };
  }

  // And the check above only sees agents THIS install manages. A second Switch
  // Console on the same host, pointed at a different Switch server, has its own
  // database and its own agents in this same directory — so the only thing that
  // knows about its agent is the credentials file it left here (CHOO-1960).
  // Refuse before minting: the writer refuses too, but by then this agent's
  // token has been minted and is unrecoverable.
  const foreignEndpoint = await foreignCredentialsOwner(
    params.sshHost,
    params.dir,
    params.name,
    server.url
  );
  if (foreignEndpoint !== null) {
    return {
      kind: 'credentials-conflict',
      endpoint: foreignEndpoint,
    };
  }

  // The cross-deployment check above passes when the slot belongs to the SAME
  // server. That is safe when this install already manages the agent (the
  // agentNameTaken check above covers it), but not when the file was written by another
  // Console — its agent is in this install's blind spot. Minting here would
  // overwrite the existing identity and destroy its token (CHOO-2560).
  const slotAgentId = await sameEndpointAgentId(
    params.sshHost,
    params.dir,
    params.name,
    server.url
  );
  if (slotAgentId !== null) {
    const [knownLocally] = await db
      .select({ id: agentsTable.id })
      .from(agentsTable)
      .where(eq(agentsTable.switchAgentId, slotAgentId))
      .limit(1);
    if (!knownLocally) {
      return { kind: 'already-configured' };
    }
  }

  // The last read-only check before minting, and an SSH probe of the host —
  // hence late, so a name conflict is answered without one. A missing directory
  // under an existing parent passes: the first write creates it (CHOO-1416).
  if (params.sshHost !== null) {
    const inspection = await inspectRemoteDir(params.sshHost, params.dir);
    if (!isUsableRemoteDir(inspection)) {
      return {
        kind: 'directory-unusable',
        sshHost: params.sshHost,
        inspection,
      };
    }
  }

  // After the probe, because this writes: Console's gitignore goes in ahead of
  // the token, and a credentials file git would still commit refuses the agent
  // here rather than after its key is minted and lost.
  const unignored = await credentialsFileRefusal(params.sshHost, params.dir, params.name);
  if (unignored !== null) return { kind: 'error', message: unignored };

  return { kind: 'ok', server, workspace: targetWorkspace, slotAgentId };
}

/**
 * The config file is the agent's whole configuration: each launch builds what
 * the provider needs from it. A definition an earlier agent of this name left
 * behind is recorded as accounted for, so nothing takes it for an edit to this
 * one.
 */
export async function writeNewAgentConfigFile(
  workdirFs: PluginFs,
  params: AddAgentParams
): Promise<void> {
  if (
    typeof params.name !== 'string' ||
    !AGENT_NAME_PATTERN.test(params.name) ||
    params.name.includes('..')
  ) {
    throw new Error(`The name ${params.name} is not a valid agent name.`);
  }
  await writeAgentConfigFile(
    workdirFs,
    params.name,
    await acknowledgeDefinition({
      workdirFs,
      repoAgents: getPlugin(params.providerId).behavior.repoAgents ?? null,
      name: params.name,
      config: {
        description: params.description,
        instructions: params.instructions,
        settings: params.definitionAttributes,
        ...(params.templateOrigin ? { template: params.templateOrigin } : {}),
      },
    })
  );
}

/**
 * The icon to register a new agent with: the one the form chose, or the
 * name-generated avatar when nothing was chosen — but only when the owning
 * server allows a name to be sent to DiceBear for that. A server that
 * disables third-party avatars gets `null` instead, even when
 * `requestedIconUrl` already carries a third-party URL: the new-agent form
 * opens on a random DiceBear avatar before anything is known about where the
 * agent will land, and may be submitted before the server has answered. The
 * server drops such an icon on registration as well; this keeps the request
 * itself from carrying one.
 */
function resolveNewAgentIconUrl(
  requestedIconUrl: string | null,
  name: string,
  avatarSettings: AvatarSettings
): string | null {
  if (avatarSettings.thirdPartyAvatarsEnabled) {
    return requestedIconUrl ?? agentAvatarUrlForNewAgent(name);
  }
  return requestedIconUrl !== null && !isThirdPartyAvatarUrl(requestedIconUrl)
    ? requestedIconUrl
    : null;
}

/** The server's avatar setting for a new agent's icon. One that cannot be read
 * counts as off: the agent is still created, with no generated icon, rather
 * than an avatar endpoint deciding whether an agent can be created at all. */
async function avatarSettingsForNewAgent(server: SwitchServer): Promise<AvatarSettings> {
  try {
    return await fetchAvatarSettings(server);
  } catch (error) {
    log.warn(
      'addAgent: could not read the server avatar setting; registering without a generated icon',
      { serverId: server.id, error: String(error) }
    );
    return { thirdPartyAvatarsEnabled: false };
  }
}

async function runAddAgent(params: AddAgentParams): Promise<AddAgentResult> {
  const checked = await checkNewAgent(params);
  if (checked.kind !== 'ok') return reportFailedCreate(params, checked);
  const { server, workspace: targetWorkspace, slotAgentId } = checked;

  const registered = await withWorkspaceSession(targetWorkspace.id, async (target) => {
    const avatarSettings = await avatarSettingsForNewAgent(target);
    return registerAgentIdentity(target, {
      name: params.name,
      description: params.description,
      displayName: params.displayName,
      repoDir: params.dir,
      agentType: knownAgentTypeForProvider(params.providerId),
      iconUrl: resolveNewAgentIconUrl(params.iconUrl, params.name, avatarSettings),
    });
  });
  if (registered.kind !== 'created') return reportFailedCreate(params, registered);

  const workdir = await resolveWorkdirFsFor(params.sshHost, params.dir);
  try {
    // Writing the per-agent Switch credentials is unconditional core behavior for
    // every provider, keyed by the agent's `name` — the single key-space every
    // reader (launch path, auto-session watcher, notification poller) uses
    // (CHOO-1440).
    await writeNeutralAgentSettingsFs(workdir, {
      slug: params.name,
      apiEndpoint: server.url,
      apiToken: registered.apiKey,
      agentId: registered.id,
      expectedAgentId: slotAgentId ?? undefined,
    });
    await writeNewAgentConfigFile(workdir.fs, params);
  } finally {
    workdir.close();
  }

  const location = await ensureLocation({
    sshHost: params.sshHost,
    dir: params.dir,
    name: params.locationName ?? basenameFromAnyPath(params.dir) ?? params.name,
  });

  const agent = await createAgent({
    id: params.id ?? randomUUID(),
    locationId: location.id,
    name: params.name,
    providerId: params.providerId,
    switchAgentId: registered.id,
    apiEndpoint: server.url,
    workspaceId: targetWorkspace.id,
    autoApprove: params.autoApprove,
    autoMode: params.autoMode,
    providerConfig: params.providerConfig ?? null,
  });

  // Creating the agent is the ask for its controller. It does not fail
  // creation when the controller cannot come up yet; it is retried.
  await autoSessionWatcher.bringUp(agent.id, 'explicit');

  await locationManager.openLocation(location);
  agentEvents._emit('agent:created', agent, params.entryPoint, 'created');
  return { kind: 'created', agent };
}
