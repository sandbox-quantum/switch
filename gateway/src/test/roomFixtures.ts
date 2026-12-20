import type { RoomSummary } from "@switch-console/switch-client/contracts/rooms";

/** A room as the room list answers it, with nothing set beyond `overrides`: no channel, no owner, no rights. */
export function roomSummary(overrides: Partial<RoomSummary> & Pick<RoomSummary, "id">): RoomSummary {
  return {
    name: overrides.id,
    description: "",
    channel_type: null,
    admin_mode: false,
    agent_count: 0,
    connected_user_count: 0,
    connected_user_names: [],
    bridge_id: null,
    bridge_display_name: null,
    bridge_type: null,
    group_id: null,
    group_name: null,
    owner_id: null,
    owner_name: null,
    read_visibility: "public",
    write_visibility: "public",
    created_at: "2026-12-01T10:00:00Z",
    archived: false,
    viewer_is_member: false,
    can_write: false,
    can_manage: false,
    can_attach: false,
    can_invite_agents: false,
    can_add_people: false,
    can_remove_members: false,
    can_unlink: false,
    can_transfer: false,
    ...overrides,
  };
}
