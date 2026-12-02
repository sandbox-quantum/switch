import { agentsStore } from '@renderer/features/locations/stores/agents-store';
import type { LocationStore } from '@renderer/features/locations/stores/location';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents-key';
import { pushesChanges } from '@renderer/features/managed-agents/use-user-changes';
import type { SessionStore } from '@renderer/features/sessions/stores/session-store';
import { serverAvailability } from '@renderer/features/switch-servers/server-availability';
import { switchRoomsStore } from '@renderer/features/switch-servers/switch-rooms-store';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { toast } from '@renderer/lib/hooks/use-toast';
import { events, rpc } from '@renderer/lib/ipc';
import { queryClient } from '@renderer/lib/query-client';
import { sidebarStore } from '@renderer/lib/stores/app-state';
import { log } from '@renderer/utils/logger';
import type { Agent } from '@shared/core/agents/agents';
import type { ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import type { AgentIconBackfill } from '@shared/core/switch-servers/switch-servers';
import { userChangesChannel } from '@shared/events/userChangesEvents';

/**
 * What the two sidebar trees agree on: which agents are in scope and which
 * sessions belong to them. Everything past that — how they are nested, what a
 * row does — is the trees' own business and deliberately not shared.
 */

/** An agent paired with its (mounted) location, for the flat sidebar list. */
export type AgentEntry = { agent: Agent; location: LocationStore };

/**
 * A location's agents that the active workspace's tree should draw.
 *
 * A location is in scope when *some* of its agents are in the active workspace,
 * but a directory can hold agents for several at once — so scope has to be
 * re-applied per agent here. Taking the location's whole list instead drew agents
 * belonging to another workspace under this one, which read as "onboarding brought
 * them across" when nothing had been onboarded at all (CHOO-2044).
 *
 * The workspace and not its server: two workspaces on one server are two separate
 * trees, and scoping on the server would draw both of them under whichever name
 * the sidebar is showing.
 */
function agentsAtLocationInScope(location: LocationStore): Agent[] {
  const activeWorkspaceId = workspacesStore.activeId;
  if (!activeWorkspaceId) return agentsStore.byLocation.get(location.id) ?? [];
  return agentsStore.agentsInWorkspaceAtLocation(location.id, activeWorkspaceId);
}

/**
 * The flat list of agents in the active-workspace scope. Switch Console shows agents
 * as a flat list — not grouped by directory (CHOO-1440).
 *
 * Newest first, then overlaid with the user's manual drag order: an agent they
 * have positioned stays where they put it, and one they have not sorts after
 * those by recency.
 */
export function scopedAgents(): AgentEntry[] {
  const entries: AgentEntry[] = [];
  for (const location of sidebarStore.filteredLocations) {
    for (const agent of agentsAtLocationInScope(location)) {
      entries.push({ agent, location });
    }
  }
  entries.sort(
    (a, b) =>
      b.agent.createdAt.localeCompare(a.agent.createdAt) || a.agent.name.localeCompare(b.agent.name)
  );
  return sidebarStore.orderAgents(entries, (entry) => entry.agent.id);
}

/**
 * Every agent in the active workspace, ignoring the agent filters.
 *
 * Room membership is a fact about a room, so the agents a room lists — and the
 * agents whose membership is fetched at all — must not depend on which filters
 * the agent view happens to have set. {@link scopedAgents} is the filtered list
 * and stays the right one for rendering the agent tree itself.
 */
export function agentsInActiveScope(): AgentEntry[] {
  const entries: AgentEntry[] = [];
  for (const location of sidebarStore.orderedLocations) {
    for (const agent of agentsAtLocationInScope(location)) {
      entries.push({ agent, location });
    }
  }
  return entries;
}

/**
 * An agent's visible sessions: the location's sessions it owns. Sessions are
 * paired to their agent by `agent_id` — the authoritative link — not by matching
 * a name frozen into the session's config against the agent's definition. A
 * session whose owning agent no longer matches by name is still shown under its
 * agent instead of silently vanishing (CHOO-1440).
 */
export function agentSessions(entry: AgentEntry): SessionStore[] {
  const all = sidebarStore.visibleSessionsForLocation(entry.location.id);
  return all.filter(
    (session) => 'agentId' in session.data && session.data.agentId === entry.agent.id
  );
}

/** Every agent in the active scope that has a Switch identity, as
 * membership-lookup keys. Unfiltered on purpose — see
 * {@link agentsInActiveScope}. */
export function switchIdentities(): { workspaceId: string; switchAgentId: string }[] {
  const identities: { workspaceId: string; switchAgentId: string }[] = [];
  for (const { agent } of agentsInActiveScope()) {
    // A moved agent's rooms come from the managed list, which drops them once it is gone.
    if (agent.workspaceId && agent.switchAgentId && !agentsStore.isMoved(agent.id)) {
      identities.push({ workspaceId: agent.workspaceId, switchAgentId: agent.switchAgentId });
    }
  }
  return identities;
}

/**
 * The user's managed agents, as the shared list last read them: their rooms
 * belong in the sidebar too, wherever the agents run. Read from each server's
 * current list only (the key `useManagedAgents` reads: server, the workspace
 * in scope there, the signed-in user), so another account's or workspace's
 * list left in the cache, or the machines kept under the same prefix, is not.
 */
export function managedIdentities(): { workspaceId: string; switchAgentId: string }[] {
  const identities = new Map<string, { workspaceId: string; switchAgentId: string }>();
  for (const server of switchServersStore.servers) {
    const userId = switchServersStore.statusFor(server.id)?.user?.id ?? null;
    if (userId === null) continue;
    const workspaceId = workspacesStore.idOnServerInScope(server.id);
    const agents = queryClient.getQueryData<unknown>([
      MANAGED_AGENTS_KEY,
      server.id,
      workspaceId,
      userId,
    ]);
    if (!Array.isArray(agents)) continue;
    for (const agent of agents as Partial<ManagedAgentView>[]) {
      if (typeof agent?.agentId !== 'string' || typeof agent.workspaceId !== 'string') continue;
      identities.set(`${agent.workspaceId}:${agent.agentId}`, {
        workspaceId: agent.workspaceId,
        switchAgentId: agent.agentId,
      });
    }
  }
  return [...identities.values()];
}

/**
 * Re-read everything the sidebar's trees are built from: this install's agents,
 * their room membership, and the room catalogue.
 *
 * One function for every "catch up with the world" trigger — first paint, window
 * focus, signing in to a server, the background reconcile, the retry button, and
 * any mutation here that changes membership. The bug this exists to prevent is
 * triggers refreshing different subsets of the same state.
 *
 * It re-reads the agent list *first* and derives the identities from that, which
 * is what makes it correct after a room is created with an agent onboarded
 * moments earlier: refreshing membership for the previously-known identities
 * would skip the new agent, and it would surface only at the next reconcile.
 */
export async function refreshSidebarRoomState(force: boolean): Promise<void> {
  roomStateReadAt = Date.now();
  await agentsStore.load();
  await Promise.all([
    switchRoomsStore.ensureMembershipsFor([...switchIdentities(), ...managedIdentities()], {
      force,
    }),
    switchRoomsStore.loadRoomNames(),
  ]);
  void giveExistingAgentsAnIcon();
}

/** The change-socket notice kind for a room of the user's (`switch_core.user_changes`). */
const ROOM_CHANGE_KIND = 'room';

/**
 * How often the room state is read again on its own while the window is
 * visible and some server it comes from does not push room changes.
 */
export const ROOM_STATE_RECONCILE_MS = 20_000;
/**
 * The same while every server pushes room changes, as the managed-agents list
 * does (`PUSHED_RECONCILE_MS` in `use-managed-agents.ts`): a safety net for a
 * notice that was lost, not the primary path. Not imported from there, which
 * would close an import cycle through this module.
 */
const ROOM_STATE_PUSHED_RECONCILE_MS = 5 * 60_000;

/** When the room state was last read, by any trigger. */
let roomStateReadAt = 0;

/**
 * Whether every connected workspace the sidebar reads rooms from has a live
 * change socket in this window that sends room notices. One that does not (an
 * older server, a socket between connections, or a workspace no socket here is
 * bound to) keeps the whole room state on the short poll.
 */
function roomChangesPushed(): boolean {
  const connected = switchRoomsStore.workspaceIdsInScope.flatMap((workspaceId) => {
    const serverId = workspacesStore.serverIdFor(workspaceId);
    return serverId !== null && switchServersStore.isConnected(serverId)
      ? [{ serverId, workspaceId }]
      : [];
  });
  return (
    connected.length > 0 &&
    connected.every(({ serverId, workspaceId }) =>
      pushesChanges(serverId, workspaceId, ROOM_CHANGE_KIND)
    )
  );
}

/**
 * Whether the background reconcile should read the room state now. A read
 * that failed is tried again at the short rate even while rooms are pushed,
 * since no notice may come to retry it.
 */
export function roomStateReconcileDue(now: number): boolean {
  const failed =
    switchRoomsStore.workspacesThatFailedToLoad.length > 0 ||
    switchRoomsStore.membershipFailedInScope;
  if (failed || !roomChangesPushed()) return true;
  return now - roomStateReadAt >= ROOM_STATE_PUSHED_RECONCILE_MS;
}

/**
 * How long a room notice waits before the room state is read again, plus up
 * to `ROOM_NOTICE_JITTER_MS` more at random. Notices that arrive meanwhile ride
 * on the same read, so a burst costs one, and the random part keeps every
 * Console one change concerns from reading in the same instant.
 */
const ROOM_NOTICE_DELAY_MS = 1_000;
const ROOM_NOTICE_JITTER_MS = 4_000;

/**
 * Refresh soon after a server says a room of this user's changed, ahead of
 * the reconcile timer, and once when a socket that sends room notices opens,
 * since changes made while it was closed were never announced.
 */
export function refreshSidebarOnRoomChanges(): () => void {
  let pending: ReturnType<typeof setTimeout> | null = null;
  const schedule = () => {
    if (pending !== null) return;
    pending = setTimeout(
      () => {
        pending = null;
        void refreshSidebarRoomState(true);
      },
      ROOM_NOTICE_DELAY_MS + Math.random() * ROOM_NOTICE_JITTER_MS
    );
  };
  const off = events.on(userChangesChannel, (event) => {
    const aboutRooms =
      event.type === 'live'
        ? event.kinds.includes(ROOM_CHANGE_KIND)
        : event.type === 'changed' &&
          event.changes.some((change) => change.kind === ROOM_CHANGE_KIND);
    if (aboutRooms) schedule();
  });
  return () => {
    off();
    if (pending !== null) clearTimeout(pending);
  };
}

/**
 * Gaps between the passes {@link refreshSidebarRoomStateAfterOnboarding} makes.
 * Spread over a few seconds rather than fired once, because the state being
 * waited for does not exist yet when onboarding returns.
 */
const POST_ONBOARD_REFRESH_GAPS_MS = [0, 2_000, 4_000];

/**
 * Catch up after onboarding an agent, whose rooms land asynchronously.
 *
 * Onboarding returns once the agent is registered, but its room membership is
 * still being written: the collaboration bridge creates the agent's bot on the
 * chat platform and adds it to the team, the platform auto-joins it to that
 * team's default channels, and only then does the bridge see those joins and
 * record the rooms. A single refresh on completion reliably loses that race and
 * leaves the new agent looking roomless until the background reconcile, so
 * re-read a few times across the window in which the server settles.
 */
export async function refreshSidebarRoomStateAfterOnboarding(): Promise<void> {
  for (const gap of POST_ONBOARD_REFRESH_GAPS_MS) {
    if (gap > 0) await new Promise((resolve) => setTimeout(resolve, gap));
    await refreshSidebarRoomState(true);
  }
}

/**
 * Fill in the avatar of any of this user's agents registered before icons
 * existed (CHOO-2171). The main process does it once per workspace per run, so
 * calling it on every refresh costs nothing after the first.
 *
 * Not awaited by the caller and never allowed to throw: the sidebar must paint
 * whether or not the gateway is reachable, and an agent without an icon still
 * shows the avatar its name generates in the meantime.
 *
 * **A failure here has to be said out loud.** That name-derived avatar makes
 * the app look finished whether or not the server accepted anything, and the
 * only place the difference shows is Slack — where the agent keeps its old
 * lettered picture with nothing explaining why.
 */
async function giveExistingAgentsAnIcon(): Promise<void> {
  // A server this Console runs that is not running has nothing to store them
  // in yet; its workspace is frozen and says so, and they are saved once it is up.
  const dormant = new Set(
    agentsInActiveScope()
      .filter(({ agent }) => agent.serverId && serverAvailability(agent.serverId) === 'dormant')
      .map(({ agent }) => agent.workspaceId)
  );
  const workspaceIds = new Set(
    switchIdentities()
      .map((identity) => identity.workspaceId)
      .filter((workspaceId) => !dormant.has(workspaceId))
  );
  for (const workspaceId of workspaceIds) {
    try {
      reportBackfill(workspaceId, await rpc.workspaces.backfillAgentIcons(workspaceId));
    } catch (cause) {
      log.warn('could not give existing agents their icons', { workspaceId, cause });
      reportOnce(workspaceId, 'failed', {
        title: 'Agent icons could not be saved',
        description:
          'Your agents show a generated icon here, but the Switch server has not stored it, so Slack and the other messaging apps may still show their old picture.',
        variant: 'destructive',
      });
    }
  }
}

/**
 * What each workspace was last told to the user about, so an unresolved
 * condition is not re-announced on every refresh.
 *
 * The caller runs on first paint, window focus, sign-in, the background
 * reconcile, the retry button and every membership-changing mutation. A
 * workspace whose server is signed out or too old to store icons fails all of
 * them, which turned one standing problem into a toast every few seconds
 * (CHOO-2344).
 *
 * Keyed by outcome, not a bare "said something already": if the situation
 * changes — a signed-out server starts answering and turns out to be too old —
 * that is news and gets said. Cleared on success so a later regression is not
 * swallowed by a record of the last one.
 */
const reportedBackfill = new Map<string, string>();

function reportOnce(workspaceId: string, outcome: string, notice: Parameters<typeof toast>[0]) {
  if (reportedBackfill.get(workspaceId) === outcome) return;
  reportedBackfill.set(workspaceId, outcome);
  toast(notice);
}

function reportBackfill(workspaceId: string, outcome: AgentIconBackfill): void {
  if (outcome.kind === 'unsupported') {
    reportOnce(workspaceId, 'unsupported', {
      title: 'This Switch server does not support agent icons yet',
      description:
        'Your agents show a generated icon here, but it cannot be saved, so they keep their old picture in Slack and the other messaging apps. Updating the server fixes it.',
      variant: 'destructive',
    });
    return;
  }
  if (outcome.kind === 'partial') {
    reportOnce(workspaceId, `partial:${outcome.failed}`, {
      title: `${outcome.failed} agent${outcome.failed === 1 ? '' : 's'} kept the old icon`,
      description:
        'Their icon could not be saved to the Switch server, so Slack and the other messaging apps may still show their old picture.',
      variant: 'destructive',
    });
    return;
  }
  // 'written' and 'disabled' both fall through here silently: a server that
  // disables third-party avatars wrote nothing on purpose, which is the
  // outcome working as intended, not a problem to surface.
  reportedBackfill.delete(workspaceId);
}
