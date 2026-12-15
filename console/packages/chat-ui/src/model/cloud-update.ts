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
  | 'done'
  | 'failed';

/** An update the owner asked for, as far as it has gone. */
export type CloudUpdate = {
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
  not_available: 'not_available',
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
  if (status === 403) return 'not_owner';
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
  target_changed: null,
  in_progress: 'An update is already in progress.',
  limit: 'Too many update requests. Try again in a minute.',
  daily_limit: "You've updated this cloud device 5 times today. Try again tomorrow.",
  busy: 'Lots of updates are running. Try again in a few minutes.',
  unknown: "The update couldn't start. Try again in a moment.",
};

/** What a failure to reach the server at all says: never the error itself. */
export const UNREACHABLE_TEXT = "Couldn't reach Switch to start the update. Try again in a moment.";

/** A release as the person reads it. */
export function releaseName(release: string | null): string {
  return release ?? 'an older version';
}

/** The update has not finished, one way or the other: the list is read more often. */
export function updateUnderway(version: CloudVersion | null | undefined): boolean {
  const state = version?.update?.state;
  return state !== undefined && state !== 'done' && state !== 'failed';
}

/** Any of these machines is being updated. */
export function anyUpdateUnderway(
  machines: readonly { version?: CloudVersion | null }[] | null | undefined
): boolean {
  return (machines ?? []).some((machine) => updateUnderway(machine.version));
}

/** Why an update didn't finish, as the card words it. */
export type FailedReason =
  /** It's back on the version it ran, agents running. */
  | 'back'
  /** It couldn't be put back either: no version is claimed. */
  | 'rollback_failed'
  /** Its agents were still replying 2 hours after the press. */
  | 'stayed_busy'
  /** A newer version came out while it waited, and is still being tested. */
  | 'newer_testing';

export function failedReason(error: string | null): FailedReason {
  if (error === 'rollback_failed' || error === 'stayed_busy' || error === 'newer_testing')
    return error;
  return 'back';
}

/** What the update section shows. */
export type UpdateView =
  | { kind: 'current' }
  | { kind: 'version' }
  | { kind: 'on-hold' }
  | { kind: 'available'; canUpdate: boolean }
  | { kind: 'asleep'; canUpdate: boolean }
  | { kind: 'asleep-queued' }
  | { kind: 'waiting'; downgraded: boolean }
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
  const canUpdate = offered && version.can_update;
  if (update) {
    switch (update.state) {
      case 'waiting':
        return sleeping
          ? { kind: 'asleep-queued' }
          : { kind: 'waiting', downgraded: update.downgraded === true };
      case 'still_busy':
        return { kind: 'still-busy' };
      case 'restarting':
      case 'starting':
        if (sleeping && update.was_asleep) return { kind: 'asleep-queued' };
        return { kind: 'steps', step: update.state };
      case 'done':
        if (sleeping && update.was_asleep && version.target !== null)
          return { kind: 'asleep-queued' };
        if (doneShown) return { kind: 'done' };
        break;
      case 'failed':
        return { kind: 'failed', reason: failedReason(update.error), canUpdate };
    }
  }
  if (version.up_to_date) return { kind: 'current' };
  if (version.on_hold) return { kind: 'on-hold' };
  if (offered || version.target !== null)
    return sleeping ? { kind: 'asleep', canUpdate } : { kind: 'available', canUpdate };
  return { kind: 'version' };
}
