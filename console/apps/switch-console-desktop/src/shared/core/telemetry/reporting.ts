/**
 * Dimensions the UI supplies to reported events.
 *
 * They live here, rather than in the telemetry module, because the renderer has
 * to name them at the point the user acts and the main process has to put them
 * in a payload — and neither may import the other's internals. Both the union
 * and the value list are exported: the union types the call sites, and the list
 * is what the renderer boundary checks a received value against, since a type
 * proves nothing about a value that crossed a process.
 *
 * Every value is a closed literal. Nothing here may become a `string`.
 */

/**
 * Which control the user reached an action from.
 *
 * Each variant is a real place in the UI that opens the relevant dialog, so a
 * value that stops being reachable shows up as a count that falls to zero rather
 * than as one nobody can place. `unknown` covers a path that did not say — a
 * machine-initiated action, or a caller added without one.
 */
export const UI_ENTRY_POINTS = [
  'command_palette',
  'sidebar',
  'server_page',
  'onboarding',
  'agent_page',
  /** A skill's page (picker or + Attach chip empty state), when creating the first agent to attach to. */
  'skill_page',
  /** A machine's page, which creates an agent on that machine. */
  'machine_page',
  /** Settings → AI providers, which sets up Switch Cloud by creating its first agent. */
  'ai_providers',
  'session_list',
  'room_row',
  'link',
  /** The template Use page, which can create agents along with its rooms. */
  'template',
  /**
   * Setting up switch-buddy, from the first run or from its own chat after the
   * first run skipped it: the buddy's `agent_created`, which is how a new buddy
   * is counted.
   */
  'switch_buddy',
  'unknown',
] as const;

export type UiEntryPoint = (typeof UI_ENTRY_POINTS)[number];

/**
 * Who started a session.
 *
 * `user` is a person pressing something in this app. `auto` is a session started
 * through the app's local automation API, with nobody at the desktop app.
 * `adopted` is a session the app discovered on a host rather than started —
 * including one the room watcher started because the agent was addressed in a
 * room. `unknown` is a caller that did not say.
 *
 * An adopted session is reported as `session_discovered` rather than as a start:
 * it is stamped when the app *noticed* it — which is when the app next ran, not
 * when the agent started — and two installs watching one host each adopt and
 * report the same session. Room-started sessions arrive as `adopted` for that
 * reason, and only while the app is running; the Switch server's own
 * `session_started`, reported by each session's host, counts them directly.
 */
export const SESSION_START_SOURCES = ['user', 'auto', 'adopted', 'unknown'] as const;

export type SessionStartSource = (typeof SESSION_START_SOURCES)[number];

/**
 * What asked for a session to be provisioned.
 *
 * `initial` is the first attempt for a session and is not reported — only a
 * retry answers "did it work the second time". The others are all retries of a
 * session that is already sitting there unprovisioned: `retry_button` is
 * someone pressing Retry, `session_click` someone clicking the session in the
 * sidebar or a session list, and `auto` the app trying again on its own — the
 * session view opening on it, or the screen a launch resumes on. Only the first
 * two are someone asking, so `auto` is reported as an event of its own.
 */
export const SESSION_PROVISION_TRIGGERS = [
  'initial',
  'auto',
  'retry_button',
  'session_click',
] as const;

export type SessionProvisionTrigger = (typeof SESSION_PROVISION_TRIGGERS)[number];

/**
 * What removed an agent: a person, or a server teardown sweeping every agent on
 * it. Declared here for the same reason as the rest — the renderer names it.
 */
export const AGENT_REMOVE_TRIGGERS = ['user', 'server_teardown'] as const;

export type AgentRemoveTrigger = (typeof AGENT_REMOVE_TRIGGERS)[number];

/** Which way round agents and rooms were joined. */
export const ROOM_AGENTS_DIRECTIONS = ['agents_to_room', 'room_to_agents'] as const;

export type RoomAgentsDirection = (typeof ROOM_AGENTS_DIRECTIONS)[number];

/**
 * What asked for an update check. The renderer names `user` (a menu item or a
 * Check button) and `startup` (a window loading); `scheduled` is the main
 * process's hourly timer. A person's check is reported as
 * `update_check_requested`, and the app's own as `update_checked`, with this as
 * its `trigger`.
 */
export const UPDATE_TRIGGERS = ['user', 'startup', 'scheduled'] as const;

export type UpdateTrigger = (typeof UPDATE_TRIGGERS)[number];
