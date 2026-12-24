import type { AgentDetail, AgentListEntry, AgentSummary } from "@switch-console/switch-client/contracts/agents";

/** An agent as the agent pages read it, with nothing set beyond `overrides`: no owner, no type, no rights. */
export function agentSummary(overrides: Partial<AgentSummary> & Pick<AgentSummary, "id">): AgentSummary {
  return {
    suspension: null,
    name: overrides.id,
    display_name: null,
    icon_url: null,
    description: "",
    connector_type: "mcp",
    connection_model: null,
    tool_count: 0,
    model_count: 0,
    owner_id: null,
    owner_name: null,
    oauth_client_id: null,
    created_at: "2026-12-01T10:00:00Z",
    parent_agent_id: null,
    known_agent_type: null,
    known_agent_options: null,
    can_manage: false,
    can_rename: false,
    can_edit_options: false,
    can_transfer: false,
    can_delete: false,
    transfer_blocked_reason: null,
    ...overrides,
  };
}

/** A row of the agent list: offline, placed on no device. */
export function agentListEntry(overrides: Partial<AgentListEntry> & Pick<AgentListEntry, "id">): AgentListEntry {
  return { ...agentSummary(overrides), status: "offline", device: null, ...overrides };
}

/** One agent in full: in no room, with no session, sub-agent or tool, open to its owner alone. */
export function agentDetail(overrides: Partial<AgentDetail> & Pick<AgentDetail, "id">): AgentDetail {
  return {
    ...agentSummary(overrides),
    agent_type: "mcp",
    integration_profile: {},
    tools: [],
    models: [],
    rooms: [],
    sessions: [],
    children: [],
    addressing_policy: null,
    can_manage_agents: false,
    can_change_manage_agents: false,
    can_grant_services: false,
    can_widen_addressing: false,
    ...overrides,
  };
}
