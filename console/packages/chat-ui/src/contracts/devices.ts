import type { ComponentType } from 'react';
import type { MachineRest } from '../model/cloud-machine-state';
import type { CloudUpdateOutcome, CloudUpdateRequest, CloudVersion } from '../model/cloud-update';
import type { Tone } from '../primitives/tone-pill';

/**
 * What a device is to the app showing it: this computer, one of its SSH hosts,
 * or neither. `cleanup`: a failed setup's device on that host, still being
 * cleaned up.
 */
export type DeviceLocal =
  | { kind: 'this-computer' }
  | { kind: 'ssh-host'; sshHost: string; cleanup?: true }
  | null;

/** `DeviceProvider.problem` for a provider whose CLI the device did not find. */
export const PROVIDER_NOT_INSTALLED = 'not installed';

/** A provider on a device, as the device last reported it. */
export type DeviceProvider = {
  provider: string;
  /** Installed and signed in. */
  ready: boolean;
  /** Why it is not ready, in a few words; null when it is. */
  problem: string | null;
  /** What the device said about it, when it said more than `problem` does. */
  detail: string | null;
  version: string | null;
  /** Where its sign-in comes from: the device's own, or one sealed to it; null when it did not say. */
  authSource: 'local' | 'sealed' | null;
  checkedAt: string | null;
};

/** An agent a device runs, as the device last saw it. */
export type DeviceAgentReport = {
  agentId: string;
  process: string;
  reason: string | null;
  detail: string | null;
};

/**
 * One of the person's devices with everything it last reported, revoked ones
 * included: what the devices list and a device's page draw.
 */
export type DeviceDetail = {
  id: string;
  name: string;
  description: string | null;
  /** The controller's kind as it enrolled: `console`, `daemon`, or `ec2` for Switch Cloud. */
  kind: string;
  state: 'online' | 'offline' | 'unknown' | 'revoked';
  /** The owner's Switch Cloud device. */
  cloud: boolean;
  /**
   * Why a Switch Cloud device is not connected when that is no trouble
   * (`deviceRest`): asleep, put away, stopped or waking. Null for any other
   * device, one that is connected, and one whose cloud machine is not known.
   */
  rest: MachineRest | null;
  local: DeviceLocal;
  /** It can be given a provider login sealed to its key. */
  acceptsLogins: boolean;
  /** Where it makes agents' workspaces; null before it has said. */
  workspacesDir: string | null;
  providers: DeviceProvider[];
  platform: { os: string; arch: string; osVersion: string } | null;
  /** The controller version it last reported. */
  version: string | null;
  connection: {
    connectedAt: string;
    disconnectedAt: string | null;
    disconnectReason: string | null;
  } | null;
  /**
   * The controller release Switch names for it; null when it names none.
   * `behind`: it runs an older version than that (false for the same or a
   * newer one, null when the two can't be ranked); absent from a server too
   * old to say, when any difference reads as behind.
   */
  release: {
    wanted: string;
    running: string | null;
    current: boolean;
    behind?: boolean | null;
  } | null;
  /**
   * The release Switch would name it but doesn't, because it runs a version on
   * the other line (a development build against a stable release, or the
   * reverse); null otherwise, and from a server too old to say.
   */
  releaseWithheld: { reason: string; named: string; running: string } | null;
  /** Who moves its controller onto another release; null when it has not said. */
  updatedBy: 'self' | 'console' | null;
  update: { target: string; state: string; problem: string | null } | null;
  resources: {
    diskFreeBytes: number;
    diskTotalBytes: number;
    memFreeBytes: number;
    memTotalBytes: number;
    sessionsRunning: number;
    sessionsMax: number;
  } | null;
  agents: DeviceAgentReport[];
  lastSeenAt: string | null;
  createdAt: string | null;
  revokedAt: string | null;
};

/** One of the person's agents as a device's page lists it, worded by the app. */
export type DeviceAgent = {
  agentId: string;
  name: string;
  iconUrl: string | null;
  /** The device it is placed on, or null when it is on none. */
  machine: { id: string } | null;
  state: { tone: Tone; label: string; detail: string | null };
  /** The working folder it runs in, when known. */
  folder: string | null;
  /** Its provider's name. */
  provider: string;
  /** Its provider's id, as the device's provider reports name it. */
  providerId: string;
};

/**
 * How the app names what a device's state is told in. Switch Console says
 * "machine" and names the Switch server; the web dashboard says "device" and
 * "Switch".
 */
export type DeviceWords = {
  machineWord: 'machine' | 'device';
  /** Who a device lost when Switch went: "the Switch server it was connected to", or "Switch". */
  switchLost: string;
  /** The Connection card's row for whether it takes a sealed login. */
  loginsRow: string;
  providerName: (provider: string) => string;
};

/** Something to act on or wait for about a device, shown above its details. */
export type DeviceNotice = { key: string; tone: Tone; title: string; body: string };

/**
 * How many of the person's agents are placed on a device, as far as their
 * agent list says: not yet read, could not be read, or a count. Removing a
 * device warns about the agents it strands, so it waits for the list.
 */
export type PlacedAgents =
  | { kind: 'known'; count: number }
  | { kind: 'loading' }
  | { kind: 'unreadable' };

/** What can be done to a device from its card and its page, and how the last try went. */
export type DeviceActions = {
  renamable: boolean;
  removable: boolean;
  restartable: boolean;
  restarting: boolean;
  /** Why Restart cannot be asked now; null when it can. */
  restartRefusal: string | null;
  rename: () => void;
  remove: () => void;
  restart: () => Promise<void>;
  error: string | null;
};

/**
 * A Switch Cloud device's version as its machine has it, and updating it:
 * `start` asks the server, `onChanged` reads the machines list again.
 */
export type DeviceCloudUpdate = {
  version: CloudVersion;
  sleeping: boolean;
  start: (request: CloudUpdateRequest) => Promise<CloudUpdateOutcome>;
  onChanged: () => void;
  /** Shows a short toast, as the app shows them: once an update is done. */
  notify: (text: string) => void;
};

/**
 * What the devices list and a device's page ask of the app: its wording, the
 * actions on a device, opening a device or an agent, and the pieces of its own
 * UI they draw.
 */
export type DevicesHost = {
  words: DeviceWords;
  useDeviceActions: (machine: DeviceDetail, placed: PlacedAgents) => DeviceActions;
  openDevice: (machine: DeviceDetail) => void;
  /** Whose a device is, under its name on its card; null where every device is the person's. */
  ownerOf: ((machine: DeviceDetail) => string | null) | null;
  openAgent: (agent: DeviceAgent) => void;
  /** Moves an agent to another device; null where the app offers no move from here. */
  moveAgent: ((agent: DeviceAgent) => void) | null;
  /** Starts a new agent on the device; null where the app offers none from here. */
  newAgent: ((machine: DeviceDetail) => void) | null;
  AgentAvatar: ComponentType<{ agent: DeviceAgent; size: number }>;
  Notice: ComponentType<{ notice: DeviceNotice }>;
  /**
   * A device's version and updating it, when it is the person's Switch Cloud
   * device and its server says what version it runs; null otherwise. Where
   * there is one, it stands in for the controller release's badge.
   */
  cloudUpdate: (machine: DeviceDetail) => DeviceCloudUpdate | null;
};
