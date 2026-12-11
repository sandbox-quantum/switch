import { release } from 'node:os';
import { resolveAppVersion } from '@main/core/app/utils';
import { log } from '@main/lib/logger';
import { resolveTelemetryConfig, type TelemetryDisabledReason } from './config';
import { isTelemetryAllowed } from './consent';
import type { TelemetryEventMap, TelemetryEventName } from './events';
import { forgetInstallId, getInstallId } from './install-id';
import type { TelemetryInternal } from './internal-account';
import { coarseOsVersion } from './os-version';
import { buildOtlpPayload, postTelemetryEvent, TelemetrySendError } from './relay-client';
import { forgetServerUserIds, serverUserIdFor } from './server-user-ids';
import { TelemetrySession } from './session';

/** OpenTelemetry's names for what `process.platform` calls darwin/win32/linux. */
const OS_TYPES: Record<string, string> = {
  darwin: 'darwin',
  win32: 'windows',
  linux: 'linux',
};

/**
 * What an event is about, beyond its own properties. `serverId` names the one
 * server it concerns, when there is one: the event is then sent under the id
 * that server reports the signed-in person under (`./server-user-ids`), and
 * under none when it has none. The server id itself is never sent. Leave it
 * out for an event that is not about one server — a launch, an update — rather
 * than guessing one.
 */
export type TrackOptions = { serverId?: string | null };

/**
 * The events about one server: those that carry its `server_kind`. Only they
 * may name a server, so only they can be sent under a person's id: an event
 * about the app alone that named one by mistake fails to compile, rather than
 * shipping a pseudonym where `docs/TELEMETRY.md` says there is none.
 */
export type ServerScopedEvent = {
  [K in TelemetryEventName]: 'server_kind' extends keyof TelemetryEventMap[K] ? K : never;
}[TelemetryEventName];

/** What an event of `K` may say it is about. */
export type TrackOptionsFor<K extends TelemetryEventName> = K extends ServerScopedEvent
  ? TrackOptions
  : { serverId?: never };

class TelemetryService {
  private reportedDisabled = new Set<TelemetryDisabledReason>();
  private appVersion: Promise<string> | null = null;
  /** Only events that are sent shape a session, so it is read after the gate. */
  private session = new TelemetrySession();
  /**
   * Whether the person is staff. Registered at boot rather than imported,
   * because it reads the servers store, which reports through this service.
   */
  private internalSource: () => Promise<TelemetryInternal> = async () => 'unknown';

  setInternalSource(source: () => Promise<TelemetryInternal>): void {
    this.internalSource = source;
  }

  /**
   * Send one event, if this build can send and the user has said yes.
   *
   * The consent gate is read here, on every event, and never cached: revoking
   * consent has to stop the next event, not the next launch. Both refusals
   * return before anything is built or opened, so consent off means no request
   * is made at all.
   *
   * The gate is read a second time immediately before the request, with no
   * await in between, because building the payload awaits the database and the
   * app version: an opt-out landing in that gap must still stop this event.
   * That second refusal also forgets the id, which the build may just have
   * minted, so an opt-out never leaves one behind.
   */
  async track<K extends TelemetryEventName>(
    name: K,
    properties: TelemetryEventMap[K],
    options: TrackOptions = {}
  ): Promise<void> {
    // Before the gate, which reads the database: the event happened now, not
    // whenever the reads that describe it finish.
    return this.trackAt(name, properties, Date.now(), false, options);
  }

  /**
   * {@link track}, for something that happened at `timeMs`. `background` says
   * nobody caused this occurrence, though events of its name are usually
   * someone's doing: it is then in no session, as a `BACKGROUND_EVENTS` event
   * always is (`./session`).
   */
  async trackAt<K extends TelemetryEventName>(
    name: K,
    properties: TelemetryEventMap[K],
    timeMs: number,
    background: boolean,
    options: TrackOptions = {}
  ): Promise<void> {
    const resolution = resolveTelemetryConfig();
    if (!resolution.enabled) {
      this.reportDisabled(resolution.reason);
      return;
    }

    if (!(await isTelemetryAllowed())) return;
    const sessionId = this.session.idFor(name, timeMs, background);

    const payload = buildOtlpPayload(name, properties, {
      clientId: await getInstallId(),
      appVersion: await this.resolveVersion(),
      osType: OS_TYPES[process.platform] ?? 'other',
      osVersion: coarseOsVersion(process.platform, release()),
      build: resolution.config.build,
      telemetryEnv: resolution.config.telemetryEnv,
      internal: await this.resolveInternal(),
      userId: options.serverId ? await this.resolveUserId(options.serverId) : null,
      timeMs,
      sessionId,
    });

    if (!(await isTelemetryAllowed())) {
      await forgetInstallId();
      await forgetServerUserIds();
      return;
    }
    await postTelemetryEvent(payload, resolution.config);
  }

  /**
   * Whether an event sent right now would actually go anywhere.
   *
   * The same two refusals `track` applies, asked in advance. A report that must
   * ask a server for what it describes uses it, to skip asking when nothing
   * could be sent; so would anything that spends a record of having reported
   * that is never given back. Nothing else should call it — everywhere else,
   * asking first and sending second is two reads of a gate that can change in
   * between, and `track` already reads it at the only moment that matters.
   */
  async canSend(): Promise<boolean> {
    return resolveTelemetryConfig().enabled && (await isTelemetryAllowed());
  }

  /** `unknown` when it cannot be read: that is the honest answer, and telemetry
   * never gets to fail a user's action. */
  private async resolveInternal(): Promise<TelemetryInternal> {
    try {
      return await this.internalSource();
    } catch (error) {
      log.warn('telemetry: could not tell whether the account is internal', { error });
      return 'unknown';
    }
  }

  /** None when it cannot be read: an event without its person still counts. */
  private async resolveUserId(serverId: string): Promise<string | null> {
    try {
      return await serverUserIdFor(serverId);
    } catch (error) {
      log.warn('telemetry: could not read the id a server reports this person under', { error });
      return null;
    }
  }

  private resolveVersion(): Promise<string> {
    this.appVersion ??= resolveAppVersion();
    return this.appVersion;
  }

  /**
   * Say once, per reason, that this build reports nothing — a build that is
   * silent should be able to explain itself. `info` rather than `warn`: a dev
   * run not reporting is the expected state, not a degraded one.
   */
  private reportDisabled(reason: TelemetryDisabledReason): void {
    if (this.reportedDisabled.has(reason)) return;
    this.reportedDisabled.add(reason);

    log.info('telemetry: not sending', { event: 'telemetry_disabled', reason });
  }
}

export const telemetryService = new TelemetryService();

/**
 * Delete the install id if sharing is off.
 *
 * Turning sharing off deletes it at the moment of the change; this covers a
 * refusal that left one behind — given in a version that kept the id, or whose
 * delete failed. Run at boot.
 */
export async function forgetInstallIdWithoutConsent(): Promise<void> {
  if (await isTelemetryAllowed()) return;
  await forgetInstallId();
  await forgetServerUserIds();
}

/**
 * Record that something happened, and get on with the work.
 *
 * This is what call sites use: it never throws, never rejects, and is never
 * awaited, so no user-facing operation can be delayed or failed by telemetry.
 * A send that does not arrive is logged with a code and dropped.
 */
export function trackEvent<K extends TelemetryEventName>(
  name: K,
  properties: TelemetryEventMap[K],
  options: TrackOptionsFor<K> = {}
): void {
  send(name, properties, Date.now(), false, options);
}

/** {@link trackEvent} for something that happened at `timeMs`, reported later. */
export function trackEventAt<K extends TelemetryEventName>(
  name: K,
  properties: TelemetryEventMap[K],
  timeMs: number,
  options: TrackOptionsFor<K> = {}
): void {
  send(name, properties, timeMs, false, options);
}

/**
 * {@link trackEvent} for an occurrence nobody caused, of an event that is
 * otherwise someone's doing — a session ended because a pass removed its
 * agent, where a person deleting it is someone using the app. It is in no
 * session, and neither starts nor prolongs one.
 */
export function trackBackgroundEvent<K extends TelemetryEventName>(
  name: K,
  properties: TelemetryEventMap[K],
  options: TrackOptionsFor<K> = {}
): void {
  send(name, properties, Date.now(), true, options);
}

function send<K extends TelemetryEventName>(
  name: K,
  properties: TelemetryEventMap[K],
  timeMs: number,
  background: boolean,
  options: TrackOptions
): void {
  void telemetryService
    .trackAt(name, properties, timeMs, background, options)
    .catch((error: unknown) => {
      log.warn('telemetry: event not sent', {
        event: 'telemetry_send_failed',
        telemetryEvent: name,
        errorCode: error instanceof TelemetrySendError ? error.code : 'unexpected',
        error: String(error),
      });
    });
}
