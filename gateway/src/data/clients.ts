import { AgentDirectory } from "@switch-console/switch-client/client/agent-directory";
import { createRoomSettingsClient } from "@switch-console/switch-client/client/room-settings-client";
import { RoomGroupsClient } from "@switch-console/switch-client/client/room-groups-client";
import { RoomsClient } from "@switch-console/switch-client/client/rooms-client";
import { gatewayCall } from "./gatewayCall";

/** The switch-client library's clients, as the dashboard's pages reach the gateway. */
export const roomsClient = new RoomsClient({ call: gatewayCall });
export const roomGroupsClient = new RoomGroupsClient({ call: gatewayCall });
export const roomSettingsClient = createRoomSettingsClient({ call: gatewayCall });
export const agentDirectory = new AgentDirectory({
  call: gatewayCall,
  warn: (message, context) => console.warn(message, context),
});
