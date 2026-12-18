/**
 * Updating a Switch Cloud device on the owner's say-so, ahead of the rollout
 * that would move it within a couple of days: what the machines list says of
 * its version and any update under way, what the update route takes and
 * answers, and how each of those reads to the person.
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

/** Why the server would not start an update. */
export type CloudUpdateRefusal =
  | 'not_owner'
  | 'not_available'
  | 'held_back'
  | 'target_changed'
  | 'in_progress'
  | 'limit'
  | 'daily_limit'
  | 'busy'
  | 'unknown';

/**
 * How asking for an update went: started (with the version as it now stands,
 * and `downgraded` when an agent began replying in the meantime, so Switch
 * waits for it instead of stopping it), or refused.
 */
export type CloudUpdateOutcome =
  | { kind: 'started'; version: CloudVersion; downgraded: boolean }
  | { kind: 'refused'; refusal: CloudUpdateRefusal };

/** How often the machines list is read again while an update is under way. */
export const UPDATE_POLL_MS = 3000;

/** How long "Updated" shows once an update is done, before the usual view. */
export const DONE_SHOWN_MS = 15_000;

const REFUSALS: Record<string, CloudUpdateRefusal> = {
  not_owner: 'not_owner',
  // Someone else's cloud device, answered as one that isn't there.
  not_found: 'not_owner',
  not_available: 'not_available',
  held_back: 'held_back',
  target_changed: 'target_changed',
  in_progress: 'in_progress',
  limit: 'limit',
  daily_limit: 'daily_limit',
  busy: 'busy',
};

/**
 * The refusal an update route's answer names: by its `code`, and by status
 * where it names none it knows (a 403 is only ever the owner check).
 */
export function updateRefusal(status: number, code: string | null): CloudUpdateRefusal {
  const named = code === null ? undefined : REFUSALS[code];
  if (named) return named;
  if (status === 403 || status === 404) return 'not_owner';
  return 'unknown';
}

/**
 * The code in an update route's error body: `{"code": …}` beside the
 * `detail`, `{"detail": {"code": …}}`, or a bare `{"detail": "<code>"}`.
 */
export function refusalCode(body: unknown): string | null {
  if (!body || typeof body !== 'object') return null;
  const record = body as Record<string, unknown>;
  if (typeof record.code === 'string') return record.code;
  const detail = record.detail;
  if (typeof detail === 'string' && detail in REFUSALS) return detail;
  if (detail && typeof detail === 'object') {
    const code = (detail as Record<string, unknown>).code;
    if (typeof code === 'string') return code;
  }
  return null;
}

/**
 * What each refusal says. `target_changed` says nothing: the page reads the
 * list again and shows the newer version.
 */
export const REFUSAL_TEXT: Record<CloudUpdateRefusal, string | null> = {
  not_owner: 'Only the person who owns this cloud device can update it.',
  not_available: "There's no update to install right now.",
  held_back:
    "This version didn't start on your cloud device. It will update once a fixed version is out.",
  target_changed: null,
  in_progress: 'An update is already in progress.',
  limit: 'Too many update requests. Try again in a minute.',
  daily_limit: "You've updated this cloud device 5 times today. Try again tomorrow.",
  busy: 'Lots of updates are running. Try again in a few minutes.',
  unknown: "The update couldn't start. Try again in a moment.",
};

/** What a failure to reach the server at all says: never the error itself. */
export const UNREACHABLE_TEXT = "Couldn't reach Switch to start the update. Try again in a moment.";

/**
 * How an up-to-date device's version reads beside it: "Up to date" by a
 * release name, "Latest" in place of one Switch has no name for.
 */
export function upToDateText(current: string | null): string {
  return current === null ? 'Latest' : 'Up to date';
}

/** An update on offer, by the release it moves to where Switch has a name for it. */
export function updateAvailableText(target: string | null): string {
  return target === null ? 'Update available' : `Update available (${target})`;
}

/** What a version line says when Switch can't tell how a nameless version stands. */
export const UNKNOWN_VERSION = 'Unknown';

/**
 * A cloud device's version in a word, where there is room for no more (the
 * Software card): its release name, else whether it is on the latest or has
 * an update offered, else "Unknown" (the list doesn't say which).
 */
export function versionName(version: CloudVersion): string {
  if (version.current !== null) return version.current;
  if (version.up_to_date) return upToDateText(null);
  if (version.update_available) return updateAvailableText(null);
  return UNKNOWN_VERSION;
}

/** The update has not finished, one way or the other: the list is read more often. */
export function updateUnderway(version: CloudVersion | null | undefined): boolean {
  const state = version?.update?.state;
  // Ready on wake may last days: nothing to follow until it wakes.
  return state !== undefined && state !== 'done' && state !== 'failed' && state !== 'ready_on_wake';
}

/** Any of these machines is being updated. */
export function anyUpdateUnderway(
  machines: readonly { version?: CloudVersion | null }[] | null | undefined
): boolean {
  return (machines ?? []).some((machine) => updateUnderway(machine.version));
}

/** Why an update didn't finish, as the card words it. */
export type FailedReason =
  /** It didn't start on the new version, and was seen running on its old one again. */
  | 'back'
  /** It was never moved: it is on the version it ran. */
  | 'unchanged'
  /** It was asleep and never moved: it wakes on the version it ran. */
  | 'unchanged_asleep'
  /** It ended before it started (the update was withdrawn, or Switch couldn't reach the cloud). */
  | 'not_started'
  /** The cloud device was paused, turned off or stopped by an admin meanwhile. */
  | 'stopped'
  /** It couldn't be put back either: no version is claimed, and the team is alerted. */
  | 'rollback_failed'
  /** Its agents were still replying 2 hours after the press. */
  | 'stayed_busy'
  /** A newer version came out while it waited, and is still being tested. */
  | 'newer_testing'
  /** A reason this app doesn't know: nothing more is claimed. */
  | 'other';

export function failedReason(error: string | null, wasAsleep: boolean): FailedReason {
  switch (error) {
    case 'start_failed':
      return 'back';
    case 'update_failed':
      return wasAsleep ? 'unchanged_asleep' : 'unchanged';
    case 'not_available':
      return 'not_started';
    case 'stopped':
    case 'rollback_failed':
    case 'stayed_busy':
    case 'newer_testing':
      return error;
    default:
      return 'other';
  }
}

/** What the card says of an update that didn't finish, `current` the version it runs. */
export function failedText(reason: FailedReason, current: string | null): string {
  switch (reason) {
    case 'back':
      return `The update didn't finish. Your cloud device is back on ${current ?? 'its previous version'} and your agents are running.`;
    case 'unchanged':
      return `The update didn't finish. Nothing changed: your cloud device is still on ${current ?? 'the same version'}.`;
    case 'unchanged_asleep':
      return `The update didn't finish. Nothing changed: your cloud device is still on ${current ?? 'the same version'} and wakes on it next time.`;
    case 'not_started':
      return "The update didn't start. Nothing changed on your cloud device.";
    case 'stopped':
      return 'The update stopped because your cloud device was paused or turned off.';
    case 'rollback_failed':
      return "The update didn't finish. We've been alerted and are looking at it.";
    case 'stayed_busy':
      return "Your agents stayed busy, so it didn't update.";
    case 'newer_testing':
      return "A newer version is being tested. You can update once it's ready.";
    case 'other':
      return "The update didn't finish.";
  }
}

/** Whether a failed update offers Try again (where the person may update). */
export function offersTryAgain(reason: FailedReason): boolean {
  return reason !== 'rollback_failed' && reason !== 'newer_testing';
}

/**
 * How often the machines list is read: every `UPDATE_POLL_MS` while an update
 * of one of them is under way, otherwise the app's own `idleMs` (or not at
 * all, when it passes `false`).
 */
export function machinesPollMs(
  machines: readonly { version?: CloudVersion | null }[] | null | undefined,
  idleMs: number | false
): number | false {
  return anyUpdateUnderway(machines) ? UPDATE_POLL_MS : idleMs;
}

/** What the update section shows. */
export type UpdateView =
  | { kind: 'current' }
  | { kind: 'version' }
  | { kind: 'on-hold' }
  | { kind: 'held-back' }
  | { kind: 'available'; canUpdate: boolean }
  | { kind: 'asleep'; canUpdate: boolean }
  | { kind: 'asleep-moving' }
  | { kind: 'asleep-queued' }
  | { kind: 'waiting'; downgraded: boolean; lateReply: boolean }
  | { kind: 'still-busy' }
  | { kind: 'steps'; step: 'restarting' | 'starting' }
  | { kind: 'done' }
  | { kind: 'failed'; reason: FailedReason; canUpdate: boolean };

/**
 * The view for a device's version: `sleeping` while it is asleep, and
 * `doneShown` while a finished update is still worth saying so.
 */
export function updateView(
  version: CloudVersion,
  sleeping: boolean,
  doneShown: boolean
): UpdateView {
  const update = version.update;
  const offered = version.update_available;
  // That version didn't start here: said in place of the failed card, until a new one is out.
  if (version.held_back && update?.state !== 'waiting' && update?.state !== 'restarting')
    return { kind: 'held-back' };
  const canUpdate = offered && version.can_update;
  if (update) {
    switch (update.state) {
      case 'waiting':
        // Asleep, it's moved without waking; "ready" only once it has been.
        return sleeping
          ? { kind: 'asleep-moving' }
          : {
              kind: 'waiting',
              downgraded: update.downgraded === true,
              lateReply: update.late_reply === true,
            };
      case 'still_busy':
        return { kind: 'still-busy' };
      case 'restarting':
      case 'starting':
        // Put to sleep for the move is not asleep: only one asleep when asked is moved without waking.
        if (sleeping && update.was_asleep && update.state === 'restarting')
          return { kind: 'asleep-moving' };
        return { kind: 'steps', step: update.state };
      case 'ready_on_wake':
        return sleeping ? { kind: 'asleep-queued' } : { kind: 'steps', step: 'starting' };
      case 'done':
        if (doneShown) return { kind: 'done' };
        break;
      case 'failed':
        return {
          kind: 'failed',
          reason: failedReason(update.error, update.was_asleep === true),
          canUpdate,
        };
    }
  }
  if (version.up_to_date) return { kind: 'current' };
  if (version.on_hold) return { kind: 'on-hold' };
  if (offered || version.target !== null)
    return sleeping ? { kind: 'asleep', canUpdate } : { kind: 'available', canUpdate };
  return { kind: 'version' };
}
