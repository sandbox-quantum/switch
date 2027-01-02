import { z } from 'zod';
import { addressingPolicySchema } from './addressing';

/** An agent of the workspace, as `GET /agents` lists it; only what a client app needs. */
export const directoryAgentSchema = z
  .object({
    id: z.string(),
    name: z.string(),
    display_name: z.string().nullable().optional(),
    icon_url: z.string().nullable().optional(),
    description: z.string(),
    owner_id: z.string().nullable().optional(),
    owner_name: z.string().nullable(),
    /** Absent from a server that predates scoped addressing, where every agent is open. */
    addressing_policy: addressingPolicySchema.optional(),
  })
  .transform((raw) => ({
    id: raw.id,
    name: raw.name,
    displayName: raw.display_name ?? null,
    iconUrl: raw.icon_url ?? null,
    description: raw.description,
    ownerId: raw.owner_id ?? null,
    ownerName: raw.owner_name,
    addressingPolicy: raw.addressing_policy ?? null,
  }));
export type DirectoryAgent = z.infer<typeof directoryAgentSchema>;

/** Why an agent is refused everything; null on an agent that is not suspended. */
export const agentSuspensionSchema = z.object({
  suspended_at: z.string(),
  reason: z.string().nullable(),
  by_role: z.enum(['owner', 'admin', 'operator']),
  /** Suspended because its owner's account is. */
  with_owner: z.boolean(),
});
export type AgentSuspension = z.infer<typeof agentSuspensionSchema>;

export const agentModelSummarySchema = z.object({
  name: z.string(),
  description: z.string(),
  provider: z.string().nullish(),
  display_name: z.string().nullish(),
});
export type AgentModelSummary = z.infer<typeof agentModelSummarySchema>;

/** An agent as the dashboard's agent pages read it (`GatewayAgentSummary`), with what the viewer may do to it. */
export const agentSummarySchema = z.object({
  suspension: agentSuspensionSchema.nullable(),
  id: z.string(),
  name: z.string(),
  /** The label people read ("Notes Helper"); null when none was chosen and the name is shown. */
  display_name: z.string().nullable(),
  /** Its picture; null for none. Absent from servers that predate it. */
  icon_url: z.string().nullish(),
  description: z.string(),
  connector_type: z.string(),
  connection_model: z.string().nullable(),
  tool_count: z.number(),
  model_count: z.number(),
  models: z.array(agentModelSummarySchema).optional(),
  owner_id: z.string().nullable(),
  owner_name: z.string().nullable(),
  /** How it is set up on its owner's machine: null to anyone who may not manage it, as `known_agent_options` is. */
  oauth_client_id: z.string().nullable(),
  created_at: z.string(),
  parent_agent_id: z.string().nullable(),
  known_agent_type: z.string().nullable(),
  known_agent_options: z.record(z.string(), z.unknown()).nullable(),
  /**
   * What the viewer may do to it, as the server decides. `can_manage` (its
   * owner or the operator): its options, icon, display name, description,
   * who may address it, and handing it on. `can_delete`: its owner, a
   * workspace or org admin, or the operator. `can_rename`: managing it, and
   * neither a sub-agent nor a parent of one. `can_edit_options`: managing it,
   * and Switch Console running it from an agent type it knows.
   */
  can_manage: z.boolean(),
  can_rename: z.boolean(),
  can_edit_options: z.boolean(),
  can_transfer: z.boolean(),
  can_delete: z.boolean(),
  /** Why it cannot be handed on, for whoever manages it; null when it can, or when they could not anyway. */
  transfer_blocked_reason: z.string().nullable(),
});
export type AgentSummary = z.infer<typeof agentSummarySchema>;

/** The device a managed agent is placed on. */
export const agentDeviceSchema = z.object({
  id: z.string(),
  name: z.string(),
  /** Whose device it is: two people's devices can share a name, as every Switch Cloud device does. */
  owner_name: z.string(),
  /** Removed from Switch: the agent stays placed on it, and runs nowhere, until its owner moves it. */
  removed: z.boolean(),
});
export type AgentDevice = z.infer<typeof agentDeviceSchema>;

/** A row of the agent list: the summary, with where the agent stands now. */
export const agentListEntrySchema = agentSummarySchema.extend({
  /** `not_tracked`: an agent that only polls, which holds nothing Switch can see between polls. */
  status: z.enum(['online', 'offline', 'not_tracked']),
  /** Named to its owner and to workspace admins; null when it is placed on none, and for anyone else. */
  device: agentDeviceSchema.nullable(),
});
export type AgentListEntry = z.infer<typeof agentListEntrySchema>;

const namedSummarySchema = z.object({ name: z.string(), description: z.string() });

export const agentRoomMembershipSchema = z.object({
  room_id: z.string(),
  room_name: z.string(),
  archived: z.boolean(),
  status: z.string(),
  room_role: z.string().nullable(),
});
export type AgentRoomMembership = z.infer<typeof agentRoomMembershipSchema>;

export const agentSessionSchema = z.object({
  room_id: z.string().nullable(),
  room_name: z.string().nullable(),
  /** `heartbeat` / `explicit` (a session row), `connection` (its own connection) or `controller` (run by its machine). */
  lifecycle: z.string(),
  state: z.string(),
  last_seen_at: z.string(),
  /** The machine running a `controller` session, named to whoever may manage the agent; else null. */
  controller_id: z.string().nullable(),
});
export type AgentSession = z.infer<typeof agentSessionSchema>;

/** One agent in full (`GatewayAgentDetail`). */
export const agentDetailSchema = agentSummarySchema.extend({
  agent_type: z.string(),
  integration_profile: z.record(z.string(), z.unknown()),
  tools: z.array(namedSummarySchema),
  models: z.array(agentModelSummarySchema),
  rooms: z.array(agentRoomMembershipSchema),
  sessions: z.array(agentSessionSchema),
  children: z.array(agentSummarySchema),
  addressing_policy: addressingPolicySchema,
  /** Whether it may act on its owner's agent management. Only the owner changes it. */
  can_manage_agents: z.boolean(),
  /** "steer" hands a message sent while it works to the running turn; "queue" always waits. Absent from older servers. */
  mid_turn_delivery: z.enum(['steer', 'queue']).optional(),
  /** Whether its CLI can take a message into a running turn at all; null for an unknown provider. */
  steers_mid_turn: z.boolean().nullish(),
  /** Its owner's alone: letting it manage their agents, and granting it their service connections. */
  can_change_manage_agents: z.boolean(),
  can_grant_services: z.boolean(),
  /** Its owner's alone: letting more people or agents address it. Whoever may manage it may still narrow who can. */
  can_widen_addressing: z.boolean(),
});
export type AgentDetail = z.infer<typeof agentDetailSchema>;

/** An agent type Switch Console knows how to run, as registering one offers it. */
export const knownAgentTypeSchema = z.object({
  key: z.string(),
  connector_type: z.string(),
  tool_count: z.number(),
  options_schema: z.record(z.string(), z.unknown()),
});
export type KnownAgentType = z.infer<typeof knownAgentTypeSchema>;

/** A registered agent, with the credentials it is shown once. */
export const agentRegisteredSchema = z.object({
  id: z.string(),
  api_key: z.string(),
  oauth_client_id: z.string().nullable(),
  oauth_client_secret: z.string().nullable(),
});
export type AgentRegistered = z.infer<typeof agentRegisteredSchema>;

/** Deleting an agent: the platforms whose clean-up failed; each finishes it when its bridge next starts. */
export const agentDeletedSchema = z.object({
  ok: z.boolean(),
  bridge_cleanup_failures: z.array(z.string()),
});
export type AgentDeleted = z.infer<typeof agentDeletedSchema>;

/** Renaming an agent: the platforms not updated yet, and the saved templates still naming it the old way. */
export const agentRenamedSchema = z.object({
  agent: agentSummarySchema,
  old_name: z.string(),
  bridge_failures: z.array(z.string()),
  templates_mentioning_old_name: z.array(z.string()),
});
export type AgentRenamed = z.infer<typeof agentRenamedSchema>;
