/**
 * The rooms a chats sidebar lists: those on no messaging app. A room on Slack,
 * Teams and the like is talked in there, and is reached from its link, its
 * agent's page or the rooms page instead.
 */
export function inAppRooms<T extends { bridgeType: string | null }>(rooms: readonly T[]): T[] {
  return rooms.filter((room) => room.bridgeType === null);
}

/** What a chats sidebar's room count counts, since it leaves out the rooms on
 * a messaging app that every other room count includes. */
export const IN_APP_ROOMS_COUNT_TITLE =
  'Rooms on no messaging app. Rooms on Slack and other messaging apps are not counted here.';

/** A chats sidebar's empty room list, saying where the other rooms went. */
export const NO_IN_APP_ROOMS =
  'No rooms here yet. Rooms on Slack and other messaging apps are not listed here.';
