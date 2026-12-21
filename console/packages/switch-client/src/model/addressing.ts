import type { AddressingPolicy, AddressingRule } from '../contracts/addressing';

const contains = (dimension: AddressingRule['users'], id: string | null) =>
  dimension === '*' || (id !== null && dimension.includes(id));

/**
 * Whether a person may address an agent in a room, as Switch decides it for
 * someone writing in Switch itself: an open policy lets everyone in,
 * otherwise a rule must match the room, its group and the person (or the
 * person is the agent's owner and the rule lets the owner in).
 */
export function admitsPerson(
  policy: AddressingPolicy,
  where: { roomId: string; groupId: string | null },
  person: { userId: string; agentOwnerId: string | null }
): boolean {
  if (policy === null || policy.rules.length === 0) return true;
  return policy.rules.some(
    (rule) =>
      contains(rule.rooms, where.roomId) &&
      contains(rule.room_groups, where.groupId) &&
      ((rule.owner && person.agentOwnerId === person.userId) || contains(rule.users, person.userId))
  );
}

const isPersonInRoomRule = (rule: AddressingRule, roomId: string, userId: string) =>
  Array.isArray(rule.rooms) &&
  rule.rooms.length === 1 &&
  rule.rooms[0] === roomId &&
  rule.room_groups === '*' &&
  Array.isArray(rule.users) &&
  rule.users.length === 1 &&
  rule.users[0] === userId &&
  Array.isArray(rule.agents) &&
  rule.agents.length === 0 &&
  !rule.owner &&
  !rule.owner_agents &&
  !rule.platform;

/** `policy` letting `userId` in, in `roomId` only; unchanged when it already does. */
export function withPersonInRoom(
  policy: AddressingPolicy,
  roomId: string,
  userId: string
): AddressingPolicy {
  if (admitsPerson(policy, { roomId, groupId: null }, { userId, agentOwnerId: null }))
    return policy;
  const rules = policy?.rules ?? [];
  return {
    rules: [
      ...rules,
      {
        rooms: [roomId],
        room_groups: '*',
        users: [userId],
        agents: [],
        owner: false,
        owner_agents: false,
        platform: false,
      },
    ],
  };
}

/** `policy` without the rule `withPersonInRoom` adds for `userId` in `roomId`, or `unchanged` when it has none. */
export function withoutPersonInRoom(
  policy: AddressingPolicy,
  roomId: string,
  userId: string
): AddressingPolicy | 'unchanged' {
  if (policy === null || !policy.rules.some((rule) => isPersonInRoomRule(rule, roomId, userId)))
    return 'unchanged';
  return { rules: policy.rules.filter((rule) => !isPersonInRoomRule(rule, roomId, userId)) };
}
