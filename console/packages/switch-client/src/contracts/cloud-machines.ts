/*
 * A person's Switch Cloud machine as the hosted-machines routes answer for it:
 * its state, its version and any update the owner asked for.
 */

export type CloudUpdateMode = 'when_idle' | 'now';

export type CloudUpdateState =
  | 'waiting'
  | 'still_busy'
  | 'restarting'
  | 'starting'
  /** Moved while asleep: checked to start on the new version when it next wakes. */
  | 'ready_on_wake'
  | 'done'
  | 'failed';

/** An update the owner asked for, as far as it has gone. */
export type CloudUpdate = {
  /**
   * The release it moves the device to; null where Switch has no name for
   * it. Absent from a server that predates it.
   */
  target?: string | null;
  mode: CloudUpdateMode;
  state: CloudUpdateState;
  started_at: string;
  /** How long a `when_idle` update waits for agents before asking again; null otherwise. */
  wait_until: string | null;
  /**
   * Why it didn't finish, as a fixed word: never shown as it is. The card
   * picks its sentence from it (`failedReason`).
   */
  error: string | null;
  /**
   * Switch is waiting for an agent that began replying though the person was
   * shown none busy. Absent from a server that predates it.
   */
  downgraded?: boolean;
  /**
   * Waiting on a reply that started after the person chose to stop replies:
   * never cut, since nobody was warned of it. Absent from a server that
   * predates it.
   */
  late_reply?: boolean;
  /** It was moved while asleep, so it starts on the new version next time. */
  was_asleep?: boolean;
};

/**
 * A cloud device's version, on its machine in the machines list. Absent from
 * servers from before it could be updated on request.
 */
export type CloudVersion = {
  /** The release it runs; null when Switch has no name for it. */
  current: string | null;
  /** The release the rollout is moving devices to, while it is behind; null otherwise. */
  target: string | null;
  /** It runs the rollout's target. Absent from a server that predates it. */
  up_to_date?: boolean;
  /** The rollout is paused or stopped. Absent from a server that predates it. */
  on_hold?: boolean;
  /**
   * The target didn't start on this device and it was moved back: not offered
   * again until a new version is out. Absent from a server that predates it.
   */
  held_back?: boolean;
  update_available: boolean;
  /** Whether the person looking may update it now. */
  can_update: boolean;
  /** How many of its agents are in the middle of a reply. */
  busy_agents: number;
  update: CloudUpdate | null;
};

/** What the update route takes. */
export type CloudUpdateRequest = {
  mode: CloudUpdateMode;
  /** The person was told agents were busy when they chose. */
  seen_busy: boolean;
  /** Keep waiting for agents after Switch said they are still busy. */
  keep_waiting?: boolean;
  /**
   * The release the page offered: if the server's target has changed since,
   * it refuses (`target_changed`) and the page shows the new one.
   */
  target?: string | null;
};

/** A Switch Cloud machine, as its owner sees it from a workspace. */
export type CloudMachine = {
  machine_id: string;
  state:
    | 'queued'
    | 'provisioning'
    | 'ready'
    | 'stopping'
    | 'stopped'
    | 'error'
    | 'retained'
    | 'deleting'
    | 'deleted';
  desired_state: 'running' | 'stopped' | 'retained' | 'deleted';
  stop_reason: 'idle' | 'owner' | null;
  stopped_by_admin: boolean;
  sleeping: boolean;
  revision: number;
  instance_type: string | null;
  error: string | null;
  error_code: string | null;
  retain_until: string | null;
  heartbeat_at: string | null;
  disk: { total_bytes: number; available_bytes: number } | null;
  memory: { total_bytes: number; available_bytes: number } | null;
  agents: string[];
  controller_id: string | null;
  /** `box` for a Switch Cloud box; absent from servers without a box cluster. */
  backend?: 'vm' | 'box';
  /**
   * A box still starting: `kind` is `first` until it has ever been ready, then
   * `wake`; `since` when the request that needed it came in; `from_pool` true
   * when a waiting box was handed out, false when one is being built (absent
   * from servers that don't say). Null otherwise; absent without a box cluster.
   */
  start?: {
    kind: 'first' | 'wake';
    since: string | null;
    waiting_for_room: boolean;
    from_pool?: boolean;
  } | null;
  /**
   * Its version and any update the owner asked for; absent from servers from
   * before a cloud device could be updated on request.
   */
  version?: CloudVersion;
};

/**
 * What telling a machine asleep or waking needs of it. Looser than
 * `CloudMachine` (plain strings), so Switch Console's own machine type, read
 * from the wire, is taken as it is.
 */
export type MachineAtRest = Pick<
  CloudMachine,
  'sleeping' | 'stopped_by_admin' | 'error_code' | 'retain_until'
> & {
  state: string;
  desired_state: string;
  backend?: string;
  start?: { kind: string; waiting_for_room?: boolean } | null;
};
