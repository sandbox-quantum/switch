/** Shared TypeScript contracts for Switch Workflows (Spotlight Canvas). */

export type WorkflowLifecycle = "draft" | "live" | "sandbox_fork" | "archived";
export type ConnectorTier = "off" | "read" | "write" | "destructive";
export type AgentAddressing = "room" | "owner" | "owner-agents" | "anyone";
export type TriggerKind = "url_pattern" | "reaction" | "schedule";

export interface WorkflowParamSpec {
  type?: string;
  label?: string | null;
  description?: string | null;
  default?: string | number | boolean | null;
  value?: string | number | boolean | null;
  enum?: string[] | null;
  required?: boolean | null;
}

export interface WorkflowAgentSpec {
  name: string;
  provider: string;
  auto_approve: boolean;
  addressing: AgentAddressing;
  directory?: string | null;
}

export interface WorkflowTriggerSpec {
  kind: TriggerKind;
  pattern?: string | null;
  emojis?: string[];
  cron?: string | null;
  timezone?: string;
  label?: string | null;
}

export interface WorkflowSkillSpec {
  id: string;
  overrides: Record<string, unknown>;
}

export interface WorkflowDocSpec {
  name: string;
  description?: string;
  instructions?: string;
  template?: string;
}

export interface WorkflowRoleSpec {
  name: string;
  instructions?: string;
  exclusive?: boolean;
}

export interface WorkflowConnectorSpec {
  service: string;
  tier: ConnectorTier;
  scope?: string | null;
}

export interface WorkflowRoomSpec {
  key: string;
  room_id?: string | null;
  name: string;
  require_private: boolean;
  role: string;
  agents: WorkflowAgentSpec[];
  triggers: WorkflowTriggerSpec[];
  skills: WorkflowSkillSpec[];
  docs: WorkflowDocSpec[];
  roles: WorkflowRoleSpec[];
  kickoff?: string | null;
  connectors: WorkflowConnectorSpec[];
}

export interface WorkflowHandoffSpec {
  from_room: string;
  to_room: string;
  label: string;
  deterministic_reactions?: string[];
  agent_criteria?: string | null;
}

export interface WorkflowSpec {
  title: string;
  description?: string;
  params?: Record<string, WorkflowParamSpec>;
  rooms: WorkflowRoomSpec[];
  handoffs: WorkflowHandoffSpec[];
}

export interface WorkflowSpecPatch {
  title?: string;
  description?: string;
  params?: Record<string, WorkflowParamSpec>;
  rooms?: WorkflowRoomSpec[];
  handoffs?: WorkflowHandoffSpec[];
}

export interface WorkflowCounts {
  rooms: number;
  agents: number;
  skills: number;
  handoffs: number;
}

export interface ConnectorStatusView {
  service: string;
  connected: boolean;
  status?: string | null;
  ceiling?: "read" | "write" | null;
  external_identity?: string | null;
  dry_run: boolean;
}

export interface WorkflowRoomView {
  key: string;
  room_id: string;
  name: string;
  require_private: boolean;
  is_sandbox: boolean;
  bridge_id?: string | null;
  external_channel_id?: string | null;
  channel_type?: string | null;
  message_count: number;
}

export interface WorkflowSummaryView {
  id: string;
  owner_id: string;
  title: string;
  lifecycle: WorkflowLifecycle;
  revision: number;
  parent_workflow_id?: string | null;
  source_template_id?: string | null;
  group_id?: string | null;
  counts: WorkflowCounts;
  created_at: string;
  updated_at: string;
}

export interface WorkflowDetailView extends WorkflowSummaryView {
  spec: WorkflowSpec;
  compiled_yaml: string;
  rooms: WorkflowRoomView[];
  connectors: ConnectorStatusView[];
}

export interface TriggerMatchView {
  kind: "url_pattern" | "reaction";
  pattern?: string | null;
  url?: string | null;
  reaction?: string | null;
  groups: Record<string, string>;
  dedupe_key: string;
}

export interface HandoffTriggerMatchView {
  from_room: string;
  to_room: string;
  label: string;
  reaction: string;
  dedupe_key: string;
}

export interface SandboxEventResult {
  workflow_id: string;
  room_key: string;
  room_id: string;
  message_id: string;
  event_id: string;
  seq: number;
  matched_triggers: TriggerMatchView[];
  matched_handoffs: HandoffTriggerMatchView[];
}

export interface SandboxSweepResult {
  workflow_id: string;
  rooms_swept: string[];
  messages_deleted: number;
}

export interface RoomChannelBinding {
  bridge_id: string;
  channel_type: "channel_public" | "channel_private";
  external_channel_id?: string | null;
}

export interface WorkflowPromoteResult {
  workflow: WorkflowDetailView;
  messages_swept: number;
  kickoffs_posted: Record<string, string>;
  saved_template_id?: string | null;
}
