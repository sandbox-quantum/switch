import { z } from 'zod';

/**
 * Items on rooms: things a plug-in (an outside service) keeps, which Switch
 * attaches to a room by pointer, with a short summary and a revision that
 * grows with every change. Content is fetched from the plug-in with a pass;
 * knowing that something changed always comes from Switch (the `item` frame
 * of the chat event stream).
 */
export const roomItemSchema = z.object({
  itemId: z.string(),
  roomId: z.string(),
  plugin: z.object({
    slug: z.string(),
    name: z.string(),
    /** Null where Switch keeps the plug-in's items itself (`kept`). */
    baseUrl: z.string().nullable(),
    kept: z.boolean().default(false),
  }),
  type: z.string(),
  /** The plug-in's own id for the item. */
  ref: z.string(),
  title: z.string(),
  summary: z.record(z.string(), z.unknown()),
  revision: z.number().int(),
  updatedAt: z.string(),
});
export type RoomItem = z.infer<typeof roomItemSchema>;

export const roomItemListSchema = z.object({ items: z.array(roomItemSchema) });
export const roomItemCreatedSchema = z.object({ item: roomItemSchema });

export type ItemAccess = 'read' | 'write';

/** A short-lived pass to show the plug-in, and where the plug-in is. */
export const itemPassSchema = z.object({
  pass: z.string(),
  url: z.string(),
  expiresAt: z.string(),
});
export type ItemPass = z.infer<typeof itemPassSchema>;

/** The chat event stream's `item` frame: an item made or changed, at `seq` in the room. */
export const itemFrameSchema = z.object({
  roomId: z.string(),
  seq: z.number().int(),
  item: roomItemSchema,
});
export const itemRemovedFrameSchema = z.object({
  roomId: z.string(),
  seq: z.number().int(),
  itemId: z.string(),
});
