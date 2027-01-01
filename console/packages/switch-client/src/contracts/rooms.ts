import { z } from 'zod';
import type { RoomAutoRouteJson, RoomRoutingJson } from '../client/room-settings-client';
import type { AgentModelOption, RoomAgentSettings, RoomSettingField } from './room-settings';

const visibilitySchema = z.enum(['public', 'private']);

/** A room as the gateway's room list answers it (`RoomSummary`), with what the viewer may do there. */
export const roomSummarySchema = z.object({
  id: z.string(),
  name: z.string(),
  description: z.string(),
  channel_type: z.string().nullable(),
  admin_mode: z.boolean(),
  agent_count: z.number(),
  connected_user_count: z.number(),
  connected_user_names: z.array(z.string()),
  bridge_id: z.string().nullable(),
  bridge_display_name: z.string().nullable(),
  /** The messaging app's platform ("slack", "mattermost"), unlike the name its admin chose; null with no channel. */
  bridge_type: z.string().nullable(),
  group_id: z.string().nullable(),
  group_name: z.string().nullable(),
  owner_id: z.string().nullable(),
  owner_name: z.string().nullable(),
  read_visibility: visibilitySchema,
  write_visibility: visibilitySchema,
  created_at: z.string(),
  /** When its newest message was sent; null when it has none. Absent from servers that predate it. */
  last_message_at: z.string().nullish(),
  archived: z.boolean(),
  /**
   * The viewer takes part in it: owns it, is in it (in Switch Console or
   * through a platform account they claimed), or owns an agent in it.
   */
  viewer_is_member: z.boolean(),
  /** The viewer is one of the room's room admins. Absent from servers that predate room admins. */
  viewer_is_room_admin: z.boolean().optional(),
  /**
   * Made in Switch Console as a chat: its people are its members, named by
   * their Switch name. Absent from servers that predate it.
   */
  is_console_chat: z.boolean().optional(),
  /**
   * What the viewer may do, as the server's room policy decides it.
   * `can_write` (owner, room admin or the platform operator): its settings,
   * roles, group and linked rooms. `can_manage` (owner or the operator): its
   * access and deleting it. `can_archive` (owner, room admin or the
   * operator), absent from servers that predate room admins, which read it
   * from `can_manage`. `can_manage_admins` (owner or the operator): choosing
   * its room admins. `can_attach`, `can_invite_agents` and `can_add_people`
   * (anyone in the room), though each agent's own addressing setting can
   * still refuse one. `can_remove_members` and `can_unlink` (owner, room
   * admin or the operator); neither membership flag is set on a direct or
   * group chat. `can_transfer` (managing it, never for a chat).
   */
  can_write: z.boolean(),
  can_manage: z.boolean(),
  can_archive: z.boolean().optional(),
  can_manage_admins: z.boolean().optional(),
  can_attach: z.boolean(),
  can_invite_agents: z.boolean(),
  can_add_people: z.boolean(),
  can_remove_members: z.boolean(),
  can_unlink: z.boolean(),
  can_transfer: z.boolean(),
  can_claim_ownership: z.boolean().optional(),
});
export type RoomSummary = z.infer<typeof roomSummarySchema>;

/** Whether the viewer may archive or unarchive the room; servers that predate room admins read it from managing it. */
export function canArchiveRoom(room: RoomSummary): boolean {
  return room.can_archive ?? room.can_manage;
}

/** A role's own fields, as a room defines it. */
export const roomRoleSpecSchema = z.object({
  name: z.string(),
  instructions: z.string(),
  exclusive: z.boolean(),
});
export type RoomRoleSpec = z.infer<typeof roomRoleSpecSchema>;

export const roomRoleDetailSchema = roomRoleSpecSchema.extend({
  /** Agent names holding the role now; a shared role may have several. */
  held_by: z.array(z.string()),
});
export type RoomRoleDetail = z.infer<typeof roomRoleDetailSchema>;

/** One of a room's room admins; `granted_by` is null once that account is gone. */
export const roomAdminEntrySchema = z.object({
  user_id: z.string(),
  name: z.string().nullable(),
  granted_by: z.string().nullable(),
  granted_at: z.string(),
});
export type RoomAdminEntry = z.infer<typeof roomAdminEntrySchema>;

/** A Switch user who takes part in a room. */
export const roomPersonSchema = z.object({ user_id: z.string(), name: z.string() });
export type RoomPerson = z.infer<typeof roomPersonSchema>;

/**
 * What deleting a room does to its platform channel when asked to: archived
 * on Slack and Mattermost, deleted on Discord, left by the bot on Telegram,
 * kept on Teams.
 */
export const channelRetirementSchema = z.enum(['archived', 'deleted', 'left', 'kept']);

const roomAgentSettingsSchema: z.ZodType<RoomAgentSettings> = z.object({
  provider: z.string().nullish(),
  model: z.string().nullish(),
  advanced_config: z.record(z.string(), z.unknown()).optional(),
  instructions: z.string().nullish(),
});

const agentModelOptionSchema: z.ZodType<AgentModelOption> = z.object({
  name: z.string(),
  description: z.string(),
  provider: z.string().nullish(),
  display_name: z.string().nullish(),
});

const roomSettingFieldSchema: z.ZodType<RoomSettingField> = z.object({
  key: z.string(),
  label: z.string(),
  type: z.string(),
  help: z.string().nullish(),
  placeholder: z.string().nullish(),
  options: z.array(z.object({ value: z.string(), label: z.string() })).nullish(),
});

const routingAgentSchema = z.object({ id: z.string(), name: z.string() });

const roomAutoRouteSchema: z.ZodType<RoomAutoRouteJson> = z.object({
  available: z.boolean(),
  reason: z.string().nullable(),
  fallback_agent: z.string().nullable(),
  fallback_agent_name: z.string().nullish(),
});

const roomRoutingJsonSchema: z.ZodType<RoomRoutingJson> = z.object({
  mode: z.enum(['auto_route', 'follow_ups', 'mentions_only', 'one_agent']),
  agent: routingAgentSchema.nullable(),
  source: z.enum(['own', 'workspace_default', 'server_default']),
  fallback_agent: routingAgentSchema.nullable(),
});

/** One room in full (`RoomDetail`). */
export const roomDetailSchema = roomSummarySchema.extend({
  /** The room's channel on its messaging app, where Switch knows how to link to it; absent from older servers. */
  external_channel_url: z.string().nullish(),
  /** The channel's name on its messaging app; absent from older servers. */
  linked_channel_name: z.string().nullish(),
  transport_room_id: z.string(),
  external_channel_id: z.string().nullable(),
  instructions: z.string().nullable(),
  observe_config: z.record(z.string(), z.unknown()).nullable(),
  agent_ids: z.array(z.string()),
  agent_statuses: z.record(z.string(), z.string()),
  /** What each agent runs with here in place of its own settings, by agent id; absent from older servers. */
  agent_room_settings: z.record(z.string(), roomAgentSettingsSchema).optional(),
  agent_settings_editable: z.array(z.string()).optional(),
  agent_settings_fields: z.record(z.string(), z.array(roomSettingFieldSchema)).optional(),
  agent_settings_models: z.record(z.string(), z.array(agentModelOptionSchema)).optional(),
  roles: z.array(roomRoleDetailSchema),
  /** Agent ids that receive room_join and room_leave events here. */
  join_event_listeners: z.array(z.string()),
  archived_at: z.string().nullable(),
  /** What deleting the room can do to its channel, as its bridge declares it; null with no channel. */
  channel_on_delete: channelRetirementSchema.nullable(),
  /** Absent on servers that predate decision routing, null with it switched off. */
  auto_route: roomAutoRouteSchema.nullish(),
  /** What happens to a message that tags no agent; absent on servers that predate it. */
  routing: roomRoutingJsonSchema.nullish(),
  /** The room's room admins, longest-standing first; absent on servers that predate them. */
  room_admins: z.array(roomAdminEntrySchema).optional(),
  /** Who the viewer could make a room admin; filled only with `can_manage_admins`. */
  room_admin_candidates: z.array(roomPersonSchema).optional(),
});
export type RoomDetail = z.infer<typeof roomDetailSchema>;

/** A new room (`POST /rooms`). */
export type CreateRoomInput = {
  name: string;
  description: string;
  instructions?: string | null;
  channel_type?: string;
  agent_ids?: string[];
  agent_names?: string[];
  /** Of `agent_ids`, those whose subagents come in too. */
  include_subagents_for?: string[];
  /** Of `agent_ids`, those that receive room_join and room_leave events here. */
  join_event_listeners?: string[];
  user_names?: string[];
  bridge_id?: string | null;
  /** With no `bridge_id` the server uses its default bridge; this asks for no channel instead. */
  internal_only?: boolean;
  external_channel_id?: string | null;
  group_id?: string | null;
  /** Left out, the room takes it from its channel: a private channel makes a private room. */
  read_visibility?: 'public' | 'private';
  roles?: RoomRoleSpec[];
};

/** A room group, the folders rooms are filed in. */
export const roomGroupSchema = z.object({
  id: z.string(),
  name: z.string(),
  description: z.string().nullable(),
  color: z.string().nullable(),
  parent_group_id: z.string().nullable(),
  room_count: z.number(),
  created_at: z.string(),
});
export type RoomGroupDetail = z.infer<typeof roomGroupSchema>;

export type CreateRoomGroupInput = {
  name: string;
  description?: string | null;
  color?: string | null;
  parent_group_id?: string | null;
};

/**
 * A group's changes. Include `parent_group_id` only to move it: the server
 * keys off its presence (null makes it top-level, absent leaves it).
 */
export type UpdateRoomGroupInput = Partial<CreateRoomGroupInput>;
