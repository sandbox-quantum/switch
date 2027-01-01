import { PageHeader } from '@switch-console/chat-ui/primitives/page-header';
import {
  PageContent,
  PageLayout,
  PageSidebarSections,
} from '@switch-console/chat-ui/primitives/page-layout';
import { observer } from 'mobx-react-lite';
import React from 'react';
import { MigrationSettingsPage } from '@renderer/features/agent-migration/migration-settings-page';
import { DevicesSettingsPage } from '@renderer/features/machines/devices-settings-page';
import { RemoteHostsSettingsPage } from '@renderer/features/remote-hosts/views/remote-hosts-view';
import { startManagedServer } from '@renderer/features/switch-servers/managed-server-actions';
import { openServerPage } from '@renderer/features/switch-servers/open-server-page';
import {
  servesWebGateway,
  webGatewayNeedsRestart,
} from '@renderer/features/switch-servers/server-gateway';
import {
  administersWorkspaceInScope,
  operatesServer,
} from '@renderer/features/switch-servers/workspace-admin';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { useAnyServerFeatureFlag, useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import { openExternalUrl } from '@renderer/lib/open-external';
import { settingsPagePath } from '@shared/core/switch-servers/dashboard-pages';
import { dashboardPageUrl, type SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { administersOrganization } from '@shared/core/workspaces/workspaces';
import { SWITCH_CONSOLE_DOCS_URL } from '@shared/urls';
import { AgentsSettingsPage } from '../agents-page/AgentsSettingsPage';
import { AccountSettingsPage } from '../pages/account-page';
import {
  ConnectorAppsSettingsPage,
  ConnectorsSettingsPage,
  DecisionRoutingSettingsPage,
  GuardrailsSettingsPage,
} from '../pages/admin-pages';
import { ApiKeysSettingsPage } from '../pages/api-keys-page';
import { LocalAppsSettingsPage } from '../pages/local-apps-page';
import { MessagingAppsSettingsPage } from '../pages/messaging-apps-page';
import { settingsServer } from '../pages/settings-server';
import { SystemStatusSettingsPage } from '../pages/system-status-page';
import {
  type SettingsItemId,
  type SettingsPageTab,
  settingsSections,
  shownSettingsTab,
} from '../settings-tabs';
import NotificationSettingsCard from './NotificationSettingsCard';
import { ProviderUsageSetting } from './ProviderUsageSetting';
import { ReplayOnboardingRow } from './ReplayOnboardingRow';
import {
  AutoGenerateSessionNamesRow,
  AutoTrustWorktreesRow,
  PreserveSessionNameCapitalizationRow,
} from './SessionSettingsRows';
import TelemetrySettingsCard from './TelemetrySettingsCard';
import ThemeCard from './ThemeCard';

export { resolveSettingsTab, type SettingsPageTab } from '../settings-tabs';

function PreferencesSettingsPage() {
  return (
    <div className="space-y-8 pb-10">
      <PageHeader
        sticky
        title="Preferences"
        description="Customize how Switch Console looks and behaves on this computer."
      />
      <ThemeCard />
      <ProviderUsageSetting />
      <AutoGenerateSessionNamesRow />
      <AutoTrustWorktreesRow />
      <PreserveSessionNameCapitalizationRow />
      <NotificationSettingsCard />
      <ReplayOnboardingRow />
      <TelemetrySettingsCard />
    </div>
  );
}

/**
 * Open a workspace's or an organization's settings in the gateway, for the
 * workspace `tenantId` names.
 */
async function openGatewaySettings(
  server: SwitchServer,
  link: 'workspace-settings' | 'organization-settings',
  tenantId: string | null
): Promise<void> {
  await openServerPage(server.id, dashboardPageUrl(server, settingsPagePath(link), tenantId));
}

const TAB_CONTENT: Record<SettingsPageTab, () => React.ReactNode> = {
  preferences: () => <PreferencesSettingsPage />,
  'messaging-apps': () => <MessagingAppsSettingsPage />,
  'clis-models': () => <AgentsSettingsPage />,
  'local-apps': () => <LocalAppsSettingsPage />,
  connectors: () => <ConnectorsSettingsPage />,
  'decision-routing': () => <DecisionRoutingSettingsPage />,
  guardrails: () => <GuardrailsSettingsPage />,
  'connector-apps': () => <ConnectorAppsSettingsPage />,
  'api-keys': () => <ApiKeysSettingsPage />,
  'remote-hosts': () => <RemoteHostsSettingsPage />,
  devices: () => <DevicesSettingsPage />,
  'managed-agents': () => <MigrationSettingsPage />,
  status: () => <SystemStatusSettingsPage />,
  account: () => <AccountSettingsPage />,
};

export const SettingsPage = observer(function SettingsPage({
  tab: activeTab,
  onTabChange,
}: {
  tab: SettingsPageTab;
  onTabChange: (tab: SettingsPageTab) => void;
}) {
  // Only offered while some server runs agent management: elsewhere there is
  // nothing to move to managed and nothing managed to look after.
  const agentManagement = useAnyServerFeatureFlag('agent_management');
  const localApps = useAnyServerFeatureFlag('local_apps');
  const { server, user } = settingsServer();
  const showConfirm = useShowModal('confirmActionModal');
  // Workspace settings are the gateway's, open to every member there. A
  // Switch this Console runs without Docker serves it once started with its
  // pages; one an older Console started is offered the restart that does.
  const restartForGateway = server !== null && webGatewayNeedsRestart(server);
  const workspaceSettings =
    server !== null && user !== null && (servesWebGateway(server) || restartForGateway);
  // The organization's settings are the gateway's too, offered to its admins.
  const workspace = server !== null ? workspacesStore.onServerInScope(server.id) : null;
  const organizationSettings =
    workspaceSettings && workspace !== null && administersOrganization(workspace);
  const serverFlags = useFeatureFlags(server?.id ?? null);
  const serviceConnections = serverFlags.service_connections;
  // What you administer is what the server says of you once signed in.
  const operator = server !== null && user !== null && operatesServer(server.id);
  const sections = settingsSections({
    hasServer: server !== null,
    agentManagement,
    localApps,
    workspaceSettings,
    organizationSettings,
    workspaceAdmin: server !== null && user !== null && administersWorkspaceInScope(server.id),
    operatesGatewaylessServer: operator && server !== null && !servesWebGateway(server),
    serviceConnections,
    // Auto-route does not exist on a server with it off, so neither does its page.
    decisionRouting: serverFlags.decision_routing,
  });
  const shownTab = shownSettingsTab(activeTab, sections);

  const select = (id: SettingsItemId) => {
    if (id === 'docs') {
      void openExternalUrl(SWITCH_CONSOLE_DOCS_URL, 'Could not open the documentation');
    } else if (id === 'workspace-settings' || id === 'organization-settings') {
      if (!server) return;
      const workspacePage = id === 'workspace-settings';
      if (restartForGateway) {
        showConfirm({
          title: 'Restart the local server?',
          description: `${workspacePage ? 'Workspace' : 'Organization'} settings are in the web gateway, which this server turns on when it restarts. Running agents reconnect once it is back.`,
          confirmLabel: 'Restart',
          onSuccess: () => startManagedServer(server),
        });
      } else {
        void openGatewaySettings(server, id, workspace?.tenantId ?? null);
      }
    } else {
      onTabChange(id);
    }
  };

  return (
    <PageLayout
      width={960}
      sidebar={
        <PageSidebarSections
          sections={sections}
          activeId={shownTab}
          onSelect={(item) => select(item.id)}
        />
      }
    >
      <PageContent>{TAB_CONTENT[shownTab]()}</PageContent>
    </PageLayout>
  );
});
