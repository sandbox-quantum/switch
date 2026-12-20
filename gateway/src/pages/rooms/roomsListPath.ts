/** Where the workspace's room list lives. */
export const ROOMS_LIST_PATH = "/rooms";

/** A notice left for the room list by whatever sends someone to it, such as
 * a room's platform channel that could not be cleaned up. */
export interface RoomsNotice {
  notice: string;
}
