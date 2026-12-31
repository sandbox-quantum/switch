import {
  type AgentRoomSettings,
  type RoomAgentSettings,
  roomAgentSettingsSchema,
} from '../contracts/room-agent-settings';
import type { ChatsClientDeps } from './chats-client';

const roomPath = (roomId: string) => `/rooms/${encodeURIComponent(roomId)}`;

/** What each agent runs with in a room, and changing it, as Switch Console's room settings do. */
export class RoomAgentSettingsClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  async get(roomId: string): Promise<RoomAgentSettings> {
    return roomAgentSettingsSchema.parse(await (await this.deps.call(roomPath(roomId), {})).json());
  }

  /**
   * Sets what `agentId` runs with in the room, whole: a field left out is the
   * agent's own again, and an empty object has it run here as everywhere.
   */
  async set(
    roomId: string,
    agentId: string,
    settings: AgentRoomSettings
  ): Promise<RoomAgentSettings> {
    return roomAgentSettingsSchema.parse(
      await (
        await this.deps.call(`${roomPath(roomId)}/agents/${encodeURIComponent(agentId)}/settings`, {
          method: 'PUT',
          body: {
            ...(settings.provider !== undefined ? { provider: settings.provider } : {}),
            model: settings.model ?? null,
            advanced_config: settings.advanced_config ?? {},
            instructions: settings.instructions ?? null,
          },
        })
      ).json()
    );
  }
}
