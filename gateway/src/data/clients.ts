import { AccountClient } from "@switch-console/switch-client/client/account-client";
import { AgentDirectory } from "@switch-console/switch-client/client/agent-directory";
import { ConnectorsClient } from "@switch-console/switch-client/client/connectors-client";
import { ManagementClient } from "@switch-console/switch-client/client/management-client";
import { createRoomSettingsClient } from "@switch-console/switch-client/client/room-settings-client";
import { RoomGroupsClient } from "@switch-console/switch-client/client/room-groups-client";
import { MessagingClient } from "@switch-console/switch-client/client/messaging-client";
import { PluginsClient } from "@switch-console/switch-client/client/plugins-client";
import { ResourcesClient } from "@switch-console/switch-client/client/resources-client";
import { RoomsClient } from "@switch-console/switch-client/client/rooms-client";
import { SkillsClient } from "@switch-console/switch-client/client/skills-client";
import { TemplateLibraryClient } from "@switch-console/switch-client/client/template-library-client";
import { WorkspaceClient } from "@switch-console/switch-client/client/workspace-client";
import { gatewayCall, managementCall } from "./gatewayCall";

/** The switch-client library's clients, as the dashboard's pages reach the gateway. */
export const roomsClient = new RoomsClient({ call: gatewayCall });
export const roomGroupsClient = new RoomGroupsClient({ call: gatewayCall });
export const roomSettingsClient = createRoomSettingsClient({ call: gatewayCall });
export const agentDirectory = new AgentDirectory({
  call: gatewayCall,
  warn: (message, context) => console.warn(message, context),
});
export const managementClient = new ManagementClient({ call: managementCall });
export const pluginsClient = new PluginsClient({ call: gatewayCall });
export const templateLibrary = new TemplateLibraryClient({ call: gatewayCall });
export const skillsClient = new SkillsClient({ call: gatewayCall });
export const resourcesClient = new ResourcesClient({ call: gatewayCall });
export const messagingClient = new MessagingClient({ call: gatewayCall });
export const connectorsClient = new ConnectorsClient({ call: gatewayCall });
export const accountClient = new AccountClient({ call: gatewayCall });
export const workspaceClient = new WorkspaceClient({ call: gatewayCall });
