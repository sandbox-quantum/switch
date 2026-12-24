import type { RepoAgentField } from '@switch-console/core/agents/plugins';
import type { AdvancedConfigValue } from '@switch-console/plugins/agents';

/**
 * An agent whose configuration lives on its Switch server: what it is, the
 * machine it runs on, and how it is doing there. The server is the source of
 * truth; Console keeps no copy.
 */
export type ManagedAgentView = {
  serverId: string;
  /** The workspace it is registered in, for its server-held settings such as who can address it. */
  workspaceId: string;
  /** The Switch agent id. */
  agentId: string;
  name: string;
  displayName: string | null;
  iconUrl: string | null;
  description: string;
  /** The machine it is placed on, or null when it is placed on none. */
  machine: ManagedMachine | null;
  desiredState: 'running' | 'stopped';
  revision: number;
  /** Whether the signed-in user owns and may edit this managed agent; undefined from older servers. */
  canEdit?: boolean;
  /** Whether the agent's controller advertises isolated multi-file skill delivery (`skills.isolated`). */
  controllerSupportsSkills?: boolean;
  /** What its machine says of its skills as a whole (`skills_note`); absent when nothing, or from older servers. */
  skillsNote?: string;
  /**
   * The template that created it, as the server's record of that run has it:
   * null for an agent no template run the server vouches for created, and
   * undefined from a server too old to say.
   */
  template?: ManagedAgentTemplate | null;
  definition: {
    provider: string;
    model: string | null;
    /** The provider's advanced configuration, keyed by its field keys; unset fields are absent. */
    advancedConfig: Record<string, AdvancedConfigValue>;
    instructions: string;
    /** The provider's own automatic review: safe actions run, risky ones ask. */
    autoMode: boolean;
    /** Bypass: every permission check skipped. Wins over `autoMode`. */
    autoApprove: boolean;
    /**
     * The working directory on its machine. The server fills in the machine's
     * workspace for the agent; null only when the machine has not said where that is.
     */
    directory: string | null;
    isolation: 'shared' | 'isolated';
  };
  /** What its machine last reported for it, or null before it has. */
  status: {
    process: string;
    attached: boolean;
    reason: string | null;
    detail: string | null;
    /** The absolute working directory it runs in; null until the machine resolved one. */
    directory: string | null;
  } | null;
};

/** The template run that created an agent: the template's id, its key for the agent, and the revision it follows. */
export type ManagedAgentTemplate = { id: string; key: string; revision: number };

/** A machine a managed agent can be placed on. */
export type ManagedMachine = {
  id: string;
  name: string;
  kind: string;
  state: 'online' | 'offline' | 'unknown' | 'revoked';
};

/** Whether the machine is the owner's Switch Cloud machine: Switch enrolls its controller as kind `ec2`. */
export function isCloudMachine(machine: Pick<ManagedMachine, 'kind'>): boolean {
  return machine.kind === 'ec2';
}

/** A provider on a machine, as the machine last reported it. */
/** `MachineProvider.problem` for a provider whose CLI the machine did not find. */
export const PROVIDER_NOT_INSTALLED = 'not installed';

/**
 * `MachineProvider.problem` for a login kept where the machine's check can't
 * read it (an OS keychain): it may well work, and a Recheck tries it with one
 * request, but it is not shown as signed in until then.
 */
export const LOGIN_NOT_CONFIRMED = 'login not confirmed';

export type MachineProvider = {
  /** The Switch definition provider id (`claude`, `codex`, …). */
  provider: string;
  /** Installed and logged in. */
  ready: boolean;
  /** Why it is not ready, in a few words; null when it is. */
  problem: string | null;
  /** What the machine said about it, when it said more than `problem` does. */
  detail: string | null;
  /** False when signing in with the provider's login command would not make it ready. */
  loginHelps: boolean;
  /**
   * The model provider whose box model login it runs on, as the machine
   * reported (its `box_model_login`), working or not; absent where none.
   */
  boxModelLogin?: string;
};

/**
 * This computer's providers as its agent controller last reported them to a
 * server: what Switch goes by when it creates an agent here, so what every
 * screen about this computer's providers shows when there is one.
 */
export type ThisComputerReport = { serverId: string; providers: MachineProvider[] };

/** How giving a machine a login went: still being taken up, taken up, or why not. */
export type MachineLoginOutcome =
  | { state: 'pending' }
  | { state: 'succeeded' }
  | { state: 'failed'; code: string; message: string };

/**
 * The key a login given to a machine would be sealed to, by its fingerprint,
 * and why Console takes it for the machine's:
 *
 * - `verified`: read from the machine itself (`machine`, an SSH host of this
 *   Console), or the key Console pinned the first time it sealed a login to
 *   the machine, which Switch still sends (`pinned`);
 * - `first-use`: no login has been sealed to this machine from here, so the
 *   key is Switch's word, pinned when a login is given;
 * - `changed`: Switch sends another key than the one pinned, so no login is
 *   sealed until the user trusts the new one;
 * - `refused`: no key here can be the machine's, and why.
 */
export type MachineSealingKey =
  | { state: 'verified'; fingerprint: string; source: 'machine' | 'pinned' }
  | { state: 'first-use'; fingerprint: string }
  | { state: 'changed'; fingerprint: string; previousFingerprint: string }
  | { state: 'refused'; reason: string };

/**
 * What a machine is to this Console: this computer, one of its SSH hosts, or
 * neither. `cleanup`: the device of a set-up on that host that failed and is
 * still being cleaned up; the host isn't a machine to place agents on.
 */
export type MachineLocal =
  | { kind: 'this-computer' }
  | { kind: 'ssh-host'; sshHost: string; cleanup?: true }
  | null;

/** One of the owner's machines on a server, with what it last reported about its providers. */
export type OwnedMachine = ManagedMachine & {
  /** Empty before the machine has reported. */
  providers: MachineProvider[];
  /**
   * It can be given a provider login sealed to its key: its controller
   * registered one.
   */
  acceptsLogins: boolean;
  /**
   * Its controller signs a provider in through a browser on the machine (the
   * server's `browser_sign_in`); null from a server too old to say.
   */
  browserSignIn: boolean | null;
  /**
   * It is a Switch Cloud box whose controller takes box model logins (the
   * server's `model_logins`); null, or absent, from a server too old to say.
   */
  modelLogins?: boolean | null;
  /**
   * It is a Switch Cloud box whose controller runs Antigravity on a Vertex AI
   * login (the server's `antigravity_vertex`); null, or absent, from a server
   * too old to say.
   */
  antigravityVertex?: boolean | null;
  /** The owner's Switch Cloud machine, offered as "Switch Cloud" rather than by name. */
  cloud: boolean;
  /**
   * Where the machine makes agents' workspaces (an agent's is `<workspacesDir>/<name>`);
   * null before it has said.
   */
  workspacesDir: string | null;
  /** Its operating system as it enrolled (`macos`, `linux`, `windows`); null when not known. */
  os: string | null;
  /** When it last reported its status; null when it never has. */
  lastSeenAt: string | null;
  local: MachineLocal;
};

/** A provider on a machine with its version and when the machine last checked it. */
export type MachineProviderDetail = MachineProvider & {
  version: string | null;
  /**
   * Where its sign-in comes from: the machine's own (`local`) or one given to
   * it from Switch Console (`sealed`); null when it has none or did not say.
   */
  authSource: 'local' | 'sealed' | null;
  checkedAt: string | null;
};

/** An agent a machine runs, as the machine last saw it. */
export type MachineAgentReport = {
  agentId: string;
  process: string;
  attached: boolean;
  activeSessions: number;
  restarts10m: number;
  since: string | null;
  reason: string | null;
  detail: string | null;
};

/**
 * One of the owner's machines as the Machines page shows it: everything Switch
 * holds about it and its last status report, revoked machines included.
 */
export type MachineDetail = Omit<OwnedMachine, 'providers'> & {
  description: string | null;
  providers: MachineProviderDetail[];
  platform: { os: string; arch: string; osVersion: string } | null;
  /** The controller version it last reported. */
  version: string | null;
  /** Its connection as Switch last recorded it: the current one, or the last; null when it never connected. */
  connection: {
    connectedAt: string;
    disconnectedAt: string | null;
    disconnectReason: string | null;
  } | null;
  /** The controller release Switch names for it; null when it names none, as for one Console updates. */
  release: {
    wanted: string;
    running: string | null;
    current: boolean;
    behind?: boolean | null;
  } | null;
  /** The release Switch would name it but doesn't, being on the other line; null otherwise. */
  releaseWithheld: { reason: string; named: string; running: string } | null;
  /** Who moves its controller onto another release; null when it has not said. */
  updatedBy: 'self' | 'console' | null;
  /** Why it does not run the release Switch names yet; null when it does or has not said. */
  update: { target: string; state: string; problem: string | null } | null;
  /** The machine's resources as last reported; null before it has. */
  resources: {
    diskFreeBytes: number;
    diskTotalBytes: number;
    memFreeBytes: number;
    memTotalBytes: number;
    sessionsRunning: number;
    sessionsMax: number;
  } | null;
  /** Each agent it runs, as it last reported; empty before it has. */
  agents: MachineAgentReport[];
  /** When it last reported its status. */
  lastSeenAt: string | null;
  /** When its last status report was observed on the machine. */
  observedAt: string | null;
  createdAt: string | null;
  revokedAt: string | null;
};

/** The settings a managed agent's page changes; a field left out stays as the server holds it. */
export type ManagedAgentChanges = {
  definition: Partial<ManagedAgentView['definition']>;
  /** Moves it to another of the owner's machines. */
  machineId?: string;
};

/**
 * One field of a provider's advanced configuration, as the server's schema
 * serves it: the shape of Console's own field descriptors, so the same form
 * renders either.
 */
export type AdvancedConfigField = Pick<
  RepoAgentField,
  'key' | 'label' | 'type' | 'help' | 'placeholder' | 'options' | 'catalogue'
>;
