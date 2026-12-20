import { z } from 'zod';
import {
  type CreateRoomGroupInput,
  type RoomGroupDetail,
  type UpdateRoomGroupInput,
  roomGroupSchema,
} from '../contracts/rooms';
import type { ChatsClientDeps } from './chats-client';

/** The most rooms one bulk request may name; the server refuses more (`BULK_ROOMS_MAX` in core's gateway schemas). */
export const BULK_ROOMS_MAX = 200;

const groupPath = (groupId: string) => `/room-groups/${encodeURIComponent(groupId)}`;

/** The workspace's room groups, the folders rooms are filed in. Filing one room is `createRoomSettingsClient().setGroup`. */
export class RoomGroupsClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  async list(): Promise<RoomGroupDetail[]> {
    return z.array(roomGroupSchema).parse(await (await this.deps.call('/room-groups', {})).json());
  }

  async create(input: CreateRoomGroupInput): Promise<RoomGroupDetail> {
    return roomGroupSchema.parse(
      await (await this.deps.call('/room-groups', { method: 'POST', body: input })).json()
    );
  }

  async update(groupId: string, input: UpdateRoomGroupInput): Promise<RoomGroupDetail> {
    return roomGroupSchema.parse(
      await (await this.deps.call(groupPath(groupId), { method: 'PATCH', body: input })).json()
    );
  }

  async delete(groupId: string): Promise<void> {
    await this.deps.call(groupPath(groupId), { method: 'DELETE' });
  }

  /** Files rooms in the group, `BULK_ROOMS_MAX` per request, one after another; answers how many it filed. */
  async assignRooms(groupId: string, roomIds: string[]): Promise<number> {
    let assigned = 0;
    for (let start = 0; start < roomIds.length; start += BULK_ROOMS_MAX) {
      const response = await this.deps.call(`${groupPath(groupId)}/rooms`, {
        method: 'PUT',
        body: { room_ids: roomIds.slice(start, start + BULK_ROOMS_MAX) },
      });
      assigned += z.object({ assigned: z.number() }).parse(await response.json()).assigned;
    }
    return assigned;
  }
}
