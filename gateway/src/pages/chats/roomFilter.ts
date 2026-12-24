/** Where a listed room's conversation is: in Switch, or on one messaging app. */
export type RoomPlace = "all" | "switch" | string;

export const ALL_ROOMS: RoomPlace = "all";
export const IN_SWITCH: RoomPlace = "switch";

type Filterable = { name: string; bridgeType: string | null };

/** The messaging apps the rooms are on, each once, in the order first met. */
export function roomApps(rooms: readonly Filterable[]): string[] {
  return [...new Set(rooms.flatMap((room) => (room.bridgeType === null ? [] : [room.bridgeType])))];
}

/** The rooms in `place` whose name contains `text`, whatever its case. */
export function filterRooms<T extends Filterable>(rooms: readonly T[], text: string, place: RoomPlace): T[] {
  const wanted = text.trim().toLowerCase();
  return rooms.filter(
    (room) =>
      (place === ALL_ROOMS ||
        (place === IN_SWITCH ? room.bridgeType === null : room.bridgeType === place)) &&
      (wanted === "" || room.name.toLowerCase().includes(wanted)),
  );
}

/**
 * The place to filter by given the one remembered: the remembered one while
 * some room is still there, otherwise every room, so a filter kept from
 * before an app was disconnected does not hide the whole list.
 */
export function heldPlace(rooms: readonly Filterable[], remembered: RoomPlace | null): RoomPlace {
  if (remembered === null || remembered === ALL_ROOMS) return ALL_ROOMS;
  if (remembered === IN_SWITCH) return rooms.some((room) => room.bridgeType === null) ? IN_SWITCH : ALL_ROOMS;
  return roomApps(rooms).includes(remembered) ? remembered : ALL_ROOMS;
}
