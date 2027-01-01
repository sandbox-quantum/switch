import { createRPCNamespace, createRPCRouter } from '../shared/lib/ipc/rpc';
import { agentMigrationController } from './core/agent-migration/controller';
import { agentTemplatesController } from './core/agent-templates/controller';
import { agentTypesController } from './core/agent-types/controller';
import { agentsController } from './core/agents/controller';
import { appController } from './core/app/controller';
import { chatsController } from './core/chats/controller';
import { embeddedControllerController } from './core/embedded-controller/controller';
import { featureFlagsController } from './core/feature-flags/controller';
import { filesController } from './core/fs/controller';
import { hostControllersController } from './core/host-controllers/controller';
import { localAppsController } from './core/local-apps/controller';
import { locationsController } from './core/locations/controller';
import { managedAgentsController } from './core/managed-agents/controller';
import { localSwitchServerController } from './core/managed-switch-server/controller';
import { remoteSwitchServerController } from './core/managed-switch-server/remote-controller';
import { onboardingController } from './core/onboarding/controller';
import { providerUsageController } from './core/provider-usage/controller';
import { providersController } from './core/providers/controller';
import { remoteHostsController } from './core/remote-hosts/controller';
import { resourceMonitorController } from './core/resource-monitor/controller';
import { roomTemplatesController } from './core/room-templates/controller';
import { sdkHostController } from './core/sdk-host/controller';
import { searchController } from './core/search/controller';
import { sessionController } from './core/sessions/controller';
import { appSettingsController } from './core/settings/controller';
import { switchRoomsController } from './core/switch-rooms/controller';
import { switchServersController } from './core/switch-servers/controller';
import { telemetryController } from './core/telemetry/controller';
import { updateController } from './core/updates/controller';
import { userChangesController } from './core/user-changes/controller';
import { viewStateController } from './core/view-state/controller';
import { workspacesController } from './core/workspaces/controller';

export const rpcRouter = createRPCRouter({
  sdkHost: sdkHostController,
  providers: providersController,
  providerUsage: providerUsageController,
  agents: agentsController,
  agentTemplates: agentTemplatesController,
  app: appController,
  chats: chatsController,
  appSettings: appSettingsController,
  update: updateController,
  resourceMonitor: resourceMonitorController,
  locations: locationsController,
  localApps: localAppsController,
  sessions: sessionController,
  viewState: viewStateController,
  search: searchController,
  switchRooms: switchRoomsController,
  switchServers: switchServersController,
  agentTypes: agentTypesController,
  workspaces: workspacesController,
  onboarding: onboardingController,
  localSwitchServer: localSwitchServerController,
  remoteSwitchServer: remoteSwitchServerController,
  remoteHosts: remoteHostsController,
  roomTemplates: roomTemplatesController,
  telemetry: telemetryController,
  embeddedController: embeddedControllerController,
  agentMigration: agentMigrationController,
  hostControllers: hostControllersController,
  managedAgents: managedAgentsController,
  featureFlags: featureFlagsController,
  userChanges: userChangesController,
  fs: createRPCNamespace({
    watch: filesController,
  }),
});

export type RpcRouter = typeof rpcRouter;
