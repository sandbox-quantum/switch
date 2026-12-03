import type { RendererTelemetryEvents } from '@shared/core/telemetry/renderer-events';

/**
 * Report something the interface observed.
 *
 * Fire-and-forget, like its counterpart in the main process: it is never
 * awaited and never throws, so nothing a user is doing can be slowed or broken
 * by reporting it. The rejection is swallowed on purpose — there is no failure
 * here a screen could act on, and the main process logs the reason.
 *
 * What may be reported, and which values each event accepts, is decided in the
 * main process. This is only the way to ask.
 *
 * The channel is imported when something is actually reported, not when this
 * module is loaded. The renderer's client reads `window` as it initialises, so a
 * static import would drag a browser global into every module that might one day
 * report — including the ones exercised without a DOM.
 */
export function report<K extends keyof RendererTelemetryEvents>(
  name: K,
  properties: RendererTelemetryEvents[K],
  /**
   * The server the moment is about, when it is about one: the main process
   * reads which kind of server it is and the person that server reports, and
   * sends neither the id nor anything else about it.
   */
  serverId: string | null = null
): void {
  void import('@renderer/lib/ipc')
    .then(({ rpc }) => rpc.telemetry.track({ name, properties, serverId }))
    .catch(() => {});
}
