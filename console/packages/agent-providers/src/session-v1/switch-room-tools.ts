/**
 * The Switch tools that act on the session's own room when the agent passes
 * no `room_id`. A row for one of them names that room (`target_room_id`), so
 * Switch shows an ordinary in-room call in full to everyone in the room while
 * a call into another room shows only to that room's members.
 *
 * Mirrored in switch-core's `session_activity/visibility.py`
 * (`OWN_ROOM_SWITCH_TOOLS`); `test_activity_visibility.py` fails if the two
 * lists differ. A Switch tool missing from both is treated as reading across
 * rooms, and its row is shown blank to people who do not manage the room.
 */
export const OWN_ROOM_SWITCH_TOOLS: readonly string[] = [
  'add_room_item',
  'assume_role',
  'create_room_document',
  'define_role',
  'delete_role',
  'delete_room_document',
  'download_attachment',
  'edit_role',
  'list_participants',
  'list_references',
  'list_roles',
  'list_room_items',
  'load_internal_documents',
  'post_message',
  'read_context',
  'release_role',
  'request_secret',
  'send_attachment',
  'send_targeted_message',
  'set_agent_room_settings',
  'update_room_document',
];

/**
 * A Switch tool's name as each provider titles it: Claude Code / DeepSeek /
 * Pi / Qwen Code `mcp__switch__read_context`, Antigravity / Junie
 * `mcp_switch_read_context`, Hermes `mcp__editor_switch_<tag>__read_context`,
 * Codex `switch.read_context`, OpenCode `switch_read_context`.
 */
const SWITCH_TOOL =
  /^(?:Run\s+)?(?:mcp__switch__|mcp_switch_|mcp__editor_switch_[^_\s]+__|switch[._])(\w+)(?:[\s:]|$)/;

/** The Switch tool `name` calls (`read_context`), or null when it is not one. */
export function switchToolName(name: string | undefined): string | null {
  return name ? (SWITCH_TOOL.exec(name)?.[1] ?? null) : null;
}

/** Whether a call to `tool` (bare name) acts on the session's own room when given no room. */
export function defaultsToOwnRoom(tool: string | null): boolean {
  return tool !== null && OWN_ROOM_SWITCH_TOOLS.includes(tool);
}
