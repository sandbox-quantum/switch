import {
  appendRuleSuggestion,
  type ConsoleLink,
  parseConsoleLink,
  type RuleSuggestion,
} from '@switch-console/chat-ui/model/console-links';
import { when } from 'mobx';
import { toast } from 'sonner';
import { settingsForAdminSection } from '@renderer/features/admin/admin-sections';
import {
  type AgentSection,
  isAgentSection,
} from '@renderer/features/managed-agents/agent-sections';
import { suggestRule } from '@renderer/features/managed-agents/rule-suggestions';
import { resolveSettingsTab } from '@renderer/features/settings/settings-tabs';
import { findBuddy } from '@renderer/features/switch-buddy/buddy-identity';
import { openServerPage } from '@renderer/features/switch-servers/open-server-page';
import { servesWebGateway } from '@renderer/features/switch-servers/server-gateway';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { administersWorkspaceInScope } from '@renderer/features/switch-servers/workspace-admin';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { showModal } from '@renderer/lib/modal/modal-provider';
import { appState } from '@renderer/lib/stores/app-state';
import type { ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import { agentPagePath } from '@shared/core/switch-servers/dashboard-pages';
import { dashboardPageUrl } from '@shared/core/switch-servers/switch-servers';

/**
 * Open the page a `switchdash://open/…` link points at: from a click in the
 * app's own chat, or handed over by the OS. A link that cannot be followed —
 * malformed, for a server this Console is not connected to, for an agent it
 * cannot show — says so rather than leaving the person where they were with
 * no idea why.
 */
export async function openConsoleLink(raw: string): Promise<void> {
  const parsed = parseConsoleLink(raw);
  if (!parsed.ok) {
    toast.error('Could not open that link', { description: parsed.reason });
    return;
  }
  const { link } = parsed;
  if (link.page === 'settings') {
    appState.navigation.navigate('settings', {
      tab: resolveSettingsTab(link.tab),
    });
    return;
  }
  const serverId = serverFor(link);
  if (serverId === null) return;
  if (switchServersStore.activeServerId !== serverId) {
    await switchServersStore.setActive(serverId);
    // The switch reports its own failure rather than raising it. Going on
    // would open the page on the server still on screen.
    if (switchServersStore.activeServerId !== serverId) {
      toast.error('Could not open that link', {
        description: switchServersStore.error ?? 'Could not switch to that server.',
      });
      return;
    }
  }
  if (link.workspace !== null && !(await scopeToWorkspace(serverId, link.workspace))) return;
  await openOnServer(serverId, link);
}

/** How long a link waits for Console to match its workspaces to the server's. */
const WORKSPACE_MATCH_WAIT_MS = 10_000;

/**
 * Scope the window to the workspace a link names, by its tenant id: a link
 * from the web dashboard points at something in the workspace the dashboard
 * was showing, which may not exist in the one on screen. False, having said
 * why, when the account is in no such workspace on the server.
 */
async function scopeToWorkspace(serverId: string, tenantId: string): Promise<boolean> {
  const find = () => workspacesStore.onServer(serverId).find((w) => w.tenantId === tenantId);
  let workspace = find();
  if (!workspace) {
    // The list may be older than the membership: read it again.
    await workspacesStore.refresh();
    workspace = find();
  }
  if (!workspace && workspacesStore.onServer(serverId).some((w) => w.tenantId === null)) {
    // A workspace Console has not matched to the server's yet, as just after
    // signing in, may be this one: give the match a moment to land.
    await when(() => find() !== undefined, { timeout: WORKSPACE_MATCH_WAIT_MS }).catch(() => {});
    workspace = find();
  }
  if (!workspace) {
    toast.error('Could not open that link', {
      description: 'It is for a workspace this Switch Console is not signed in to.',
    });
    return false;
  }
  if (workspacesStore.activeId !== workspace.id) {
    try {
      await workspacesStore.setActive(workspace.id);
    } catch (cause) {
      toast.error('Could not open that link', {
        description: `Could not switch to ${workspace.name}: ${String(cause)}`,
      });
      return false;
    }
  }
  return true;
}

/** The server a link means: the one it names, else the one on screen. */
function serverFor(link: ConsoleLink): string | null {
  if (link.server === null) {
    const active = switchServersStore.activeServerId;
    if (active === null)
      toast.error('Could not open that link', {
        description: 'Connect to a Switch server first.',
      });
    return active;
  }
  const origin = originOf(link.server);
  // An older server's link may name the separate host its dashboard is on.
  const match = switchServersStore.servers.find(
    (server) =>
      origin !== null &&
      [server.url, server.dashboardUrl].some((own) => own !== null && originOf(own) === origin)
  );
  if (!match) {
    toast.error('Could not open that link', {
      description: `It is for ${link.server}, which this Switch Console is not connected to.`,
    });
    return null;
  }
  return match.id;
}

function originOf(address: string): string | null {
  try {
    return new URL(address).origin;
  } catch {
    return null;
  }
}

async function openOnServer(serverId: string, link: ConsoleLink): Promise<void> {
  const navigation = appState.navigation;
  switch (link.page) {
    case 'home':
      navigation.navigate('server', { serverId });
      return;
    case 'server':
      openServerSettings(serverId);
      return;
    case 'agents':
      navigation.navigate('serverAgents', { serverId });
      return;
    case 'agents/new':
      navigation.navigate('serverAgents', { serverId });
      showModal('addAgentModal', { entryPoint: 'link', machine: null });
      return;
    case 'agent':
      await openAgent(serverId, link.id!, isAgentSection(link.tab) ? link.tab : null, null);
      return;
    case 'agent-rule':
      await openAgent(serverId, link.id!, 'settings', link.rule);
      return;
    case 'rooms':
      navigation.navigate('serverRooms', { serverId });
      return;
    case 'room':
      navigation.navigate('room', { roomId: link.id! });
      return;
    case 'chat':
      navigation.navigate('chat', { serverId, roomId: link.id!, agentId: null });
      return;
    case 'buddy':
      await openBuddy(serverId, link.tab);
      return;
    case 'templates':
      navigation.navigate('templates', {
        serverId,
        ...(link.tab ? { kind: link.tab as 'agent' | 'room' | 'group' } : {}),
      });
      return;
    case 'template':
      if (link.use) navigation.navigate('templateUse', { serverId, templateId: link.id! });
      else navigation.navigate('templateDetail', { serverId, templateId: link.id! });
      return;
    case 'messaging-apps/connect':
      navigation.navigate('settings', { tab: 'messaging-apps' });
      // Connecting an app is the workspace admins'; anyone else can only link
      // their own account, which Settings does.
      if (administersWorkspaceInScope(serverId)) {
        showModal('connectMessagingAppModal', { serverId, onClosed: () => {} });
      }
      return;
    case 'connections':
      navigation.navigate('connectors', { serverId });
      return;
    case 'connector':
      navigation.navigate('connectors', { serverId, connector: link.id! });
      return;
    case 'invite': {
      const workspaceId = workspacesStore.idOnServerInScope(serverId);
      if (workspaceId === null) {
        toast.error('Could not open that link', {
          description: 'Open a workspace on this server first.',
        });
        return;
      }
      showModal('invitePeopleModal', { workspaceId });
      return;
    }
    case 'admin':
      openAdmin(serverId, link.tab);
      return;
    case 'settings':
      return;
  }
}

/**
 * The Server page exists only for a server this Console runs; for any other
 * the link lands on its home and says why.
 */
function openServerSettings(serverId: string): void {
  const server = switchServersStore.servers.find((listed) => listed.id === serverId);
  if (server?.managed) {
    appState.navigation.navigate('managedServer', { serverId });
    return;
  }
  appState.navigation.navigate('server', { serverId });
  toast.error('This server has no Server page here', {
    description:
      "Someone else runs it, so its start, stop and update settings aren't in this Switch Console.",
  });
}

/**
 * What Admin held is in Settings now, for the workspace's admins. Whoever runs
 * the server without administering it is looking for its status, and is sent
 * there; anyone else lands on the home and is told why.
 */
function openAdmin(serverId: string, tab: string | null): void {
  if (!administersWorkspaceInScope(serverId)) {
    if (switchServersStore.servers.find((listed) => listed.id === serverId)?.managed) {
      appState.navigation.navigate('managedServer', { serverId });
      return;
    }
    appState.navigation.navigate('server', { serverId });
    toast.error('These settings are for workspace admins', {
      description: 'Ask an admin of this workspace to change these.',
    });
    return;
  }
  appState.navigation.navigate('settings', settingsForAdminSection(tab));
}

/**
 * switch-buddy's page: its agent page once it exists, on the section the link's tab
 * names, else the page that sets it up, where there are no tabs yet.
 */
async function openBuddy(serverId: string, tab: string | null): Promise<void> {
  const agents = await rpc.managedAgents.list(serverId).catch(() => null);
  const buddy = findBuddy(agents);
  if (buddy === null) {
    appState.navigation.navigate('switchBuddy', { serverId });
    return;
  }
  appState.navigation.navigate('managedAgent', {
    serverId,
    agentId: buddy.agentId,
    name: buddy.name,
    ...(isAgentSection(tab) ? { section: tab } : {}),
  });
}

/**
 * An agent's page is its managed-agent page, on the section the link names,
 * with the rule an `agent-rule` link suggests waiting in its settings once the
 * window is on them. Kept where they were by the prompt about unsaved
 * changes, the person is left no rule to find later. Console has no page for
 * an agent it does not manage: where the server has a web dashboard, the
 * person is offered the agent's page there instead.
 */
async function openAgent(
  serverId: string,
  agentId: string,
  section: AgentSection | null,
  rule: RuleSuggestion | null
): Promise<void> {
  // Null where the server does not run agent management, so manages none of them.
  let agents: ManagedAgentView[] | null;
  try {
    agents = await rpc.managedAgents.list(serverId);
  } catch (cause) {
    toast.error('Could not open that agent', {
      description: failureText(cause, 'Could not read your agents on this server.'),
    });
    return;
  }
  const agent = agents?.find((listed) => listed.agentId === agentId) ?? null;
  if (agent === null) {
    const onDashboard = agentDashboardUrl(serverId, agentId, section, rule);
    if (onDashboard === null) {
      toast.error('Could not open that agent', {
        description:
          "It isn't one of your agents on this server, so it has no page here, and this server has no web dashboard to open it on.",
      });
      return;
    }
    toast.error('That agent has no page in Switch Console', {
      description: "It isn't one of your agents on this server. Its page is on the web dashboard.",
      action: {
        label: 'Open on the web dashboard',
        onClick: () => void openServerPage(serverId, onDashboard),
      },
    });
    return;
  }
  const opened = await appState.navigation.tryNavigate('managedAgent', {
    serverId,
    agentId,
    name: agent.name,
    ...(section !== null ? { section } : {}),
  });
  if (opened && rule !== null) suggestRule(serverId, agentId, rule, appState.navigation);
}

/** The dashboard's sections of an agent's page, by the section each is in Console. */
const DASHBOARD_AGENT_SECTIONS: Record<AgentSection, string> = {
  settings: 'settings',
  skills: 'skills',
  connections: 'connectors',
  // The dashboard has no secrets page: a person's secrets are sealed in Console only.
  secrets: 'settings',
};

/**
 * The agent's page on the server's web dashboard, in the workspace on
 * screen, on the section a link names and with the rule it suggests; null
 * where the server serves no dashboard.
 */
function agentDashboardUrl(
  serverId: string,
  agentId: string,
  section: AgentSection | null,
  rule: RuleSuggestion | null
): string | null {
  const server = switchServersStore.servers.find((listed) => listed.id === serverId);
  if (!server || !servesWebGateway(server)) return null;
  const tenantId = workspacesStore.onServerInScope(serverId)?.tenantId ?? null;
  const url = new URL(
    dashboardPageUrl(server, agentPagePath(encodeURIComponent(agentId)), tenantId)
  );
  if (section !== null) url.searchParams.set('section', DASHBOARD_AGENT_SECTIONS[section]);
  if (rule !== null) appendRuleSuggestion(rule, url.searchParams);
  return url.href;
}
