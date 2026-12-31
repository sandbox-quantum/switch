import { z } from 'zod';

/**
 * What an agent runs with in one room in place of its own settings: a model,
 * some of its provider's advanced settings, and instructions added after its
 * own. The room's owner and admins, and the agent's own owner, may change
 * them, for managed agents.
 */
export const agentRoomSettingsSchema = z.object({
  provider: z.string().nullish(),
  model: z.string().nullish(),
  advanced_config: z.record(z.string(), z.unknown()).nullish(),
  instructions: z.string().nullish(),
});
export type AgentRoomSettings = z.infer<typeof agentRoomSettingsSchema>;

/** One selectable model an agent advertises, with optional provider and label. */
export const agentModelOptionSchema = z.object({
  name: z.string(),
  description: z.string(),
  provider: z.string().nullish(),
  display_name: z.string().nullish(),
});
export type AgentModelOption = z.infer<typeof agentModelOptionSchema>;

/** One of a provider's advanced settings a room may set, as the form offers it. */
export const agentSettingFieldSchema = z.object({
  key: z.string(),
  label: z.string(),
  type: z.enum(['text', 'textarea', 'number', 'boolean', 'list', 'select']),
  help: z.string().nullish(),
  placeholder: z.string().nullish(),
  /** A select's choices; the first, `""`, is the agent's own. */
  options: z.array(z.object({ value: z.string(), label: z.string() })).nullish(),
});
export type AgentSettingField = z.infer<typeof agentSettingFieldSchema>;

/** The agent settings part of `GET /rooms/{id}`. */
export const roomAgentSettingsSchema = z.object({
  /** By agent id; an agent that runs here as everywhere is left out. */
  agent_room_settings: z.record(z.string(), agentRoomSettingsSchema).default({}),
  /** The agents whose settings here the caller may change. */
  agent_settings_editable: z.array(z.string()).default([]),
  /** For each of those, the advanced settings a room may set. */
  agent_settings_fields: z.record(z.string(), z.array(agentSettingFieldSchema)).default({}),
  /** For each direct agent in the room that advertises selectable models, its catalog. */
  agent_settings_models: z.record(z.string(), z.array(agentModelOptionSchema)).default({}),
});
export type RoomAgentSettings = z.infer<typeof roomAgentSettingsSchema>;
