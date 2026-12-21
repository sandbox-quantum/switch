import { z } from 'zod';
import {
  type CreateRoomInput,
  type RoomDetail,
  type RoomSummary,
  roomDetailSchema,
  roomSummarySchema,
} from '../contracts/rooms';
import type { ChatsClientDeps } from './chats-client';
import { allPages } from './paged';

const roomPath = (roomId: string) => `/rooms/${encodeURIComponent(roomId)}`;

const agentCandidatesSchema = z.object({ agent_ids: z.array(z.string()) });

/**
 * The workspace's rooms: every room the person may read, one room in full,
 * making a room, and its agents. Changing, archiving and deleting a room, and
 * its routing, roles and schedules, are `createRoomSettingsClient`'s.
 */
export class RoomsClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  private async json<T>(
    path: string,
    schema: z.ZodType<T>,
    request: { method?: string; body?: unknown } = {}
  ): Promise<T> {
    return schema.parse(await (await this.deps.call(path, request)).json());
  }

  /** The rooms the person may read, every page; archived ones only when asked for, and only those whose name matches `search`. */
  async list(options: { includeArchived: boolean; search?: string }): Promise<RoomSummary[]> {
    const params = new URLSearchParams();
    if (options.search) params.set('search', options.search);
    if (options.includeArchived) params.set('include_archived', 'true');
    const query = params.toString();
    return z
      .array(roomSummarySchema)
      .parse(await allPages(this.deps.call, `/rooms${query ? `?${query}` : ''}`, 'the room list'));
  }

  async get(roomId: string): Promise<RoomDetail> {
    return this.json(roomPath(roomId), roomDetailSchema);
  }

  async create(input: CreateRoomInput): Promise<RoomDetail> {
    return this.json('/rooms', roomDetailSchema, { method: 'POST', body: input });
  }

  /** Brings agents into the room; `includeSubagentsFor` names those whose subagents come too. */
  async addAgents(
    roomId: string,
    agentIds: string[],
    includeSubagentsFor: string[]
  ): Promise<RoomDetail> {
    return this.json(`${roomPath(roomId)}/agents`, roomDetailSchema, {
      method: 'POST',
      body: {
        agent_ids: agentIds,
        include_subagents_for: includeSubagentsFor.length > 0 ? includeSubagentsFor : undefined,
      },
    });
  }

  async removeAgent(roomId: string, agentId: string): Promise<RoomDetail> {
    return this.json(
      `${roomPath(roomId)}/agents/${encodeURIComponent(agentId)}`,
      roomDetailSchema,
      {
        method: 'DELETE',
      }
    );
  }

  /**
   * The agents the person may bring in, as the server's invite rule decides:
   * into `roomId`, less those already there, or into a new room when null.
   * Null when the server predates the route; a picker then offers every agent
   * and leaves the refusal to the invite.
   */
  async agentCandidates(roomId: string | null): Promise<string[] | null> {
    const query = roomId === null ? '' : `?room_id=${encodeURIComponent(roomId)}`;
    try {
      return (await this.json(`/rooms/agent-candidates${query}`, agentCandidatesSchema)).agent_ids;
    } catch (error) {
      if (isNotFound(error)) return null;
      throw error;
    }
  }
}

/** A 404 from whichever error type the app's `call` raises: each carries its `status`. */
function isNotFound(error: unknown): boolean {
  return (
    typeof error === 'object' &&
    error !== null &&
    'status' in error &&
    (error as { status: unknown }).status === 404
  );
}

/** Of `agents`, the ones a picker may offer given the candidates: all when unknown. */
export function invitableAgents<T extends { id: string }>(
  agents: readonly T[],
  candidateIds: readonly string[] | null | undefined
): T[] {
  if (!candidateIds) return [...agents];
  const allowed = new Set(candidateIds);
  return agents.filter((agent) => allowed.has(agent.id));
}
