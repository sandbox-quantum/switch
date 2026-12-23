import type { CloudVersion, MachineAtRest } from './cloud-machines';
import type { ServedProviderSupport } from './providers';

/*
 * Agent management (`/management`): the machines (agent controllers) that run
 * managed agents, the agents placed on them, the providers they run, and the
 * operations sent to them. Every refusal comes back as
 * {"error": {"code", "message", "retryable"}}.
 */

/** A provider's id, one of those the providers list names. */
export type Provider = string;

/**
 * Which account a Kiro browser sign-in is with, as Switch sends it
 * (`params.kiro`): Google or GitHub, or the organization's IAM Identity
 * Center at its start URL and region. A Builder ID, Kiro's default, is sent
 * as no choice at all, so a machine whose controller predates the choice
 * still signs in with one.
 */
export type KiroSignInChoice =
  | { via: 'google' | 'github' }
  | { via: 'identity-center'; start_url: string; region: string };

/** What a browser sign-in is started with, beside the provider: for Kiro, the account chosen. */
export type BrowserSignInOptions = { kiro?: KiroSignInChoice };

/** One field of a provider's advanced configuration, as the server describes it. */
export interface AdvancedField {
  key: string;
  label: string;
  type: 'text' | 'textarea' | 'number' | 'boolean' | 'list' | 'select';
  help: string | null;
  placeholder: string | null;
  /** A select's choices, the first (value "") meaning unset; null for other types. */
  options: { value: string; label: string }[] | null;
  catalogue: { kind: 'model' | 'model-variant'; model_field?: string } | null;
}

/**
 * A provider a definition can name, with what Switch can do for it beyond
 * running it (`ServedProviderSupport`: the logins a machine can be given,
 * its browser sign-in, Switch Cloud, this computer's sign-in).
 */
export interface ProviderInfo extends ServedProviderSupport {
  id: Provider;
  label: string;
  advanced_fields: AdvancedField[];
  /** Whether its CLI reviews each action itself, so an agent of it can run in auto mode. */
  supports_auto_mode: boolean;
  /** Whether a new agent of it starts in auto mode, where it has one: false where its auto mode reviews nothing. */
  new_agent_auto_mode: boolean;
  /** Whether a new agent of it starts with bypass permissions on: only Cursor, which has no auto mode. */
  new_agent_auto_approve: boolean;
  /**
   * Whether a new agent of it placed on a Switch Cloud machine starts with
   * bypass permissions on: only Pi, which has no review of its own. Absent
   * from a server older than it.
   */
  new_agent_auto_approve_on_cloud?: boolean;
}

export type DesiredState = 'running' | 'stopped';
export type Isolation = 'shared' | 'isolated';
/**
 * `online`: its controller's socket to Switch is attached. `offline`: it was
 * connected and is not now (stopped, asleep, cut off, or the Switch server
 * holding it went away). `unknown`: it has never connected. `revoked`: removed
 * from Switch.
 */
export type ControllerState = 'online' | 'offline' | 'unknown' | 'revoked';

/** The machine's connection as Switch last recorded it: the current one, or the last. */
export interface ControllerConnection {
  /** When its socket last attached. */
  connected_at: string;
  /** Null while it is connected, and when the Switch server holding it was lost long ago. */
  disconnected_at: string | null;
  /**
   * Null while it is connected; else `socket_closed`, `heartbeat_lapsed`, `taken_over`,
   * `revoked`, `server_shutdown` or `server_lost`.
   */
  disconnect_reason: string | null;
}

export interface Platform {
  os: string;
  arch: string;
  os_version: string;
}

export interface ProviderStatus {
  provider: string;
  installed: boolean;
  version: string | null;
  auth: 'ok' | 'expired' | 'missing' | 'unconfirmed' | 'unknown' | string;
  auth_source: string | null;
  checked_at: string;
  reason?: string | null;
  /** What went wrong signing it in, in the controller's words. */
  auth_problem?: string | null;
  /** The model provider whose box model login it signs in with, where that is its login. */
  box_model_login?: string | null;
}

export interface AgentStatus {
  agent_id: string;
  applied_revision: number | null;
  process: string;
  attached: boolean;
  sessions: { active: number; ids: string[] };
  restarts_10m: number;
  oom_kills: number;
  since: string;
  reason?: string | null;
  detail?: string | null;
}

export interface StatusReport {
  seq: number;
  observed_at: string;
  controller: {
    version: string;
    protocol: number;
    assignment_revision: number;
    /** Who moves it onto another release; absent from older controllers. */
    updated_by?: 'self' | 'console';
    /** What it can do (`agent.secrets`, …); absent from older controllers. */
    features?: string[];
  };
  machine: {
    platform: Platform;
    disk_free_bytes: number;
    disk_total_bytes: number;
    mem_free_bytes: number;
    mem_total_bytes: number;
    sessions_running: number;
    sessions_max: number;
  };
  providers: ProviderStatus[];
  tools: { tool: string; state: string; reason?: string | null }[];
  agents: AgentStatus[];
  /** Why the controller does not run the release Switch names yet; absent when it does, and from older controllers. */
  update?: ControllerUpdate | null;
}

export interface ControllerUpdate {
  /** The version it is moving to. */
  target: string;
  state: 'waiting_idle' | 'failed' | 'restart_needed';
  problem?: string | null;
}

/** The controller release Switch tells a machine to run, and whether it runs it. */
export interface ControllerReleaseState {
  wanted: string;
  /** The version it last reported; null before it has reported one. */
  running: string | null;
  current: boolean;
  /** It runs an older version than `wanted`; null when they can't be ranked. Absent from older servers. */
  behind?: boolean | null;
}

/** The release Switch would name a device but doesn't: it runs a version on the other release line. */
export interface ReleaseWithheld {
  reason: string;
  named: string;
  running: string;
}

export interface Controller {
  id: string;
  name: string;
  /** What its owner says the machine is for; null when none was given. */
  description: string | null;
  kind: 'console' | 'daemon' | 'ec2';
  platform: Platform | null;
  version: string | null;
  state: ControllerState;
  /** When it last reported its status. */
  last_seen_at: string | null;
  /** Null when it has never connected. */
  connection: ControllerConnection | null;
  status: StatusReport | null;
  /** Null when Switch names no release for it, as for a Switch Console machine, which updates with Console. */
  release: ControllerReleaseState | null;
  /** Null unless the line rule withheld the release Switch names; absent from older servers. */
  release_withheld?: ReleaseWithheld | null;
  assignment_revision: number;
  created_at: string;
  revoked_at: string | null;
  /** What the caller may do to it: rename, describe and ask it to re-check
   * its providers; and revoke it. */
  can_edit: boolean;
  can_remove: boolean;
  /** The key a provider login is sealed to for it; null for a controller that keeps none. Absent from older servers. */
  public_key?: { alg: string; key: string; key_id: string } | null;
  /** Where it makes agents' folders (an agent's is `<workspaces_dir>/<name>`); null before it has said. */
  workspaces_dir?: string | null;
  /** Its controller signs a provider in through a browser: false for one too old to, or that has not said yet. */
  browser_sign_in: boolean;
  /**
   * Its controller takes box model logins (`model:<model provider>`): a Switch
   * Cloud box that says so. Absent from servers older than box model logins.
   */
  model_logins?: boolean;
  /**
   * Its controller runs Antigravity on a Vertex AI login through its provider
   * gateway: a Switch Cloud box that says so. Absent from older servers.
   */
  antigravity_vertex?: boolean;
  /**
   * Its controller restarts itself when asked (run by Switch Console or as a
   * service): false for one that says it runs by hand, null for one too old to
   * say either way. Absent from older servers.
   */
  can_restart?: boolean | null;
}

export interface Definition {
  provider: Provider;
  model: string | null;
  instructions: string;
  /** The provider's own automatic review: safe actions run, risky ones still ask. */
  auto_mode: boolean;
  /** Bypass: every permission check skipped. Wins over `auto_mode`. */
  auto_approve: boolean;
  directory: string | null;
  isolation: Isolation;
  /** The provider's advanced configuration, as Switch Console edits it; unset fields are absent. */
  advanced_config: Record<string, string | number | boolean | string[]>;
}

export interface ManagedAgent {
  agent_id: string;
  name: string;
  display_name: string | null;
  icon_url: string | null;
  description: string;
  controller_id: string | null;
  controller_name?: string | null;
  controller_kind?: string | null;
  controller_state: ControllerState | null;
  /** Whether the agent's controller advertises isolated multi-file skill delivery (`skills.isolated`). */
  controller_supports_skills?: boolean;
  /** What the agent's machine says of its skills as a whole, or null; absent
   * from older servers. Values this client doesn't know mean nothing to it. */
  skills_note?: string | null;
  desired_state: DesiredState;
  revision: number;
  definition: Definition;
  status: AgentStatus | null;
  created_at: string;
  updated_at: string;
  /** The template run that created it, as the server vouches for it; absent from older servers. */
  template?: { id: string; key: string; revision?: number | null } | null;
  /** What the caller may do to it: start, stop, restart and edit it; and
   * stop managing it. */
  can_edit: boolean;
  can_delete: boolean;
}

export interface Operation {
  id: string;
  controller_id: string;
  agent_id: string | null;
  kind: string;
  params: Record<string, unknown>;
  state: 'pending' | 'claimed' | 'succeeded' | 'failed' | 'cancelled' | 'expired';
  lease_expires_at: string | null;
  result: Record<string, unknown> | null;
  /** The device's latest progress report while it works on it; absent from older servers. */
  progress?: {
    message: string;
    sign_in?: { url: string; user_code?: string; needs_code: boolean };
  } | null;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface EnrollmentCode {
  code: string;
  expires_at: string;
  /**
   * The Switch API address a controller enrolls against, as the server is
   * configured with it (`GATEWAY_PUBLIC_URL`); null when it is not. This
   * page's own address is no stand-in: a gateway need not serve the agent API.
   */
  server_url: string | null;
  /**
   * Whether a device other than the one Switch runs on could enroll here at
   * all, and if not, why, in Switch's own words: Switch Console runs it, or
   * its public address only reaches the computer it runs on. Absent from a
   * server from before it said, where any device may try.
   */
  remote_devices?: { supported: boolean; reason: string | null };
}

/** What a device is, as people tell them apart. */
export type DeviceType = 'computer' | 'remote_ssh' | 'cloud';

/** A device in the workspace's list, as the caller may see it: everyone's to
 *  an admin, their own to anyone else. Removed devices are left out. */
export interface WorkspaceDevice {
  id: string;
  name: string;
  description: string | null;
  kind: Controller['kind'];
  type: DeviceType;
  platform: Platform | null;
  version: string | null;
  state: ControllerState;
  last_seen_at: string | null;
  created_at: string;
  owner_id: string;
  owner_name: string;
  /** The providers it last reported, by id. */
  providers: Provider[];
  agents_total: number;
  agents_running: number;
  /** Null when it has never connected. */
  connection: ControllerConnection | null;
  /** Null when Switch names no release for it (`updated_by_console`). */
  release: ControllerReleaseState | null;
  /** Null unless the line rule withheld the release Switch names; absent from older servers. */
  release_withheld?: ReleaseWithheld | null;
  /** Where it last said it stands in moving to the release; null when it said nothing. */
  update: ControllerUpdate | null;
  /** Switch Console updates its controller, so it follows no release Switch names. */
  updated_by_console: boolean;
  /** Each provider as it last reported it: installed or not, and its sign-in. */
  provider_reports: ProviderStatus[];
  /** Rename and describe it; ask it to re-check its providers; remove it.
   *  Its owner does the first two, and its owner or an admin removes it, but
   *  nobody renames or removes a cloud device: Switch does. */
  can_edit: boolean;
  can_recheck: boolean;
  can_remove: boolean;
  /** For a Switch Cloud device, what of its machine says whether it rests
   *  (`cloudMachineRest`), whoever's it is. Null for any other device, and
   *  for a cloud device on no machine serving the workspace. */
  cloud_rest: MachineAtRest | null;
  /** A Switch Cloud device's version, for whoever sees it; only its owner
   *  may update it. Absent for any other device, and from older servers. */
  cloud_version?: CloudVersion;
}

/** A managed agent in the workspace's list, as the caller may see it. */
export interface WorkspaceManagedAgent {
  agent_id: string;
  name: string;
  display_name: string | null;
  provider: Provider;
  controller_id: string | null;
  controller_name: string | null;
  controller_kind: Controller['kind'] | null;
  controller_state: ControllerState | null;
  desired_state: DesiredState;
  /** What its device last reported of it; null before it has, and for one
   *  placed nowhere. */
  process: string | null;
  /** Why it is in that state, and more on it, when its device said. */
  process_reason: string | null;
  process_detail: string | null;
  /** Its device runs an older revision of its definition than the latest. */
  updating: boolean;
  owner_id: string;
  owner_name: string;
  /** Start, stop, restart and edit it: its owner. Stop managing it, or delete
   *  it: its owner or an admin. */
  can_edit: boolean;
  can_delete: boolean;
}

export interface WorkspaceDevices {
  devices: WorkspaceDevice[];
  managed_agents: WorkspaceManagedAgent[];
  operations: Operation[];
}

/** Which of the organization's workspaces a row of Organization › Devices is in. */
export interface InWorkspace {
  workspace_id: string;
  workspace_name: string;
}

/** Every device and managed agent in the organization's workspaces, as an
 *  admin of each sees them, each saying which workspace it is in. */
export interface OrganizationDevices {
  devices: (WorkspaceDevice & InWorkspace)[];
  managed_agents: (WorkspaceManagedAgent & InWorkspace)[];
}
