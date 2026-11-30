import { CLIENT_HEADER, CLIENT_NAME, gatewayFetch } from "../data/gatewayFetch";
import type { WebEventName, WebEventProperties } from "./events";

/** Reporting what people do in the dashboard: queued here, and posted in
 * batches to the server it is served by (`POST /gateway/telemetry/events`),
 * which checks each against its catalogue and sends it on. Nothing is sent
 * until the server has said it reports telemetry at all (`telemetry_enabled`
 * in `/auth/config`), and nothing about reporting may ever fail or slow the
 * page: every failure is a warning in the console and a lost event.
 *
 * Inert until `startReporting` (called once, by `main.tsx`): a page rendered
 * on its own, as in a test, queues what it reports and sends nothing. */

const ENDPOINT = "/gateway/telemetry/events";
const CONFIG = "/gateway/auth/config";
/** The most the server takes in one post. */
export const MAX_BATCH = 25;
/** Events held while it is not yet known whether the server wants them. */
export const MAX_WAITING = 200;
/** How long an event waits for others to go with it. */
export const FLUSH_MS = 2_000;

interface Queued {
  name: WebEventName;
  properties: Record<string, string>;
}

type Wanted = "unknown" | "yes" | "no";

let waiting: Queued[] = [];
let wanted: Wanted = "unknown";
let started = false;
let asking: Promise<void> | null = null;
let timer: ReturnType<typeof setTimeout> | null = null;
let askFailed = false;

/** Report one event. Never throws. */
export function report<E extends WebEventName>(name: E, properties: WebEventProperties<E>): void {
  try {
    if (wanted === "no") return;
    waiting.push({ name, properties: { ...(properties as Record<string, string>) } });
    if (waiting.length > MAX_WAITING) waiting = waiting.slice(-MAX_WAITING);
    schedule();
  } catch (err) {
    console.warn("Could not report a usage event", err);
  }
}

/** What the server said about reporting, when a page has already asked
 * (`fetchAuthConfig`), so reporting need not ask again. */
export function learnTelemetryEnabled(enabled: boolean | undefined): void {
  if (enabled === undefined) return;
  wanted = enabled ? "yes" : "no";
  if (!enabled) waiting = [];
  else schedule();
}

function onHidden(): void {
  if (document.visibilityState === "hidden") sendBeforeLeaving();
}

/** How long reporting waits at start for a page to ask the server's
 * configuration anyway (the sign-in page does) before asking itself. */
export const ASK_AFTER_MS = 500;

/** Start sending: once, when the dashboard starts. Asks early whether the
 * server wants usage, so what a page reports just before it navigates away
 * (accepting an invitation reloads the page) is not lost for not knowing. */
export function startReporting(): void {
  if (started) return;
  started = true;
  window.addEventListener("pagehide", sendBeforeLeaving);
  document.addEventListener("visibilitychange", onHidden);
  setTimeout(() => {
    if (wanted === "unknown") void askWhetherWanted();
  }, ASK_AFTER_MS);
  schedule();
}

function schedule(): void {
  if (!started || timer !== null || waiting.length === 0) return;
  timer = setTimeout(() => {
    timer = null;
    void flush();
  }, FLUSH_MS);
}

async function askWhetherWanted(): Promise<void> {
  asking ??= (async () => {
    try {
      const res = await gatewayFetch(CONFIG);
      const body: unknown = res.ok ? await res.json() : null;
      const enabled =
        body && typeof body === "object" && "telemetry_enabled" in body
          ? (body as { telemetry_enabled: unknown }).telemetry_enabled === true
          : false;
      learnTelemetryEnabled(enabled);
    } catch (err) {
      // Asked again later: a server that did not answer has not said no.
      if (!askFailed) console.warn("Could not ask Switch whether it reports usage", err);
      askFailed = true;
    } finally {
      asking = null;
    }
  })();
  return asking;
}

function take(): Queued[][] {
  const batches: Queued[][] = [];
  for (let at = 0; at < waiting.length; at += MAX_BATCH)
    batches.push(waiting.slice(at, at + MAX_BATCH));
  waiting = [];
  return batches;
}

/** Post what is waiting. Exported for tests. */
export async function flush(): Promise<void> {
  try {
    if (wanted === "unknown") await askWhetherWanted();
    if (wanted !== "yes") return;
    for (const batch of take()) await post(batch);
  } catch (err) {
    console.warn("Could not send usage events", err);
  } finally {
    schedule();
  }
}

async function post(batch: Queued[]): Promise<void> {
  const res = await gatewayFetch(ENDPOINT, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ events: batch }),
  });
  if (res.ok) return;
  const detail: unknown = await res
    .json()
    .then((body: unknown) => (body && typeof body === "object" && "detail" in body ? body.detail : null))
    .catch(() => null);
  console.warn(
    res.status === 400
      ? "Switch refused usage events the dashboard should not have sent"
      : `Switch did not take usage events (${res.status})`,
    detail,
  );
}

/** The page is going away: what is waiting goes now, in requests the
 * browser finishes after the page has gone. */
function sendBeforeLeaving(): void {
  if (wanted !== "yes" || waiting.length === 0) return;
  if (timer !== null) {
    clearTimeout(timer);
    timer = null;
  }
  for (const batch of take()) {
    fetch(ENDPOINT, {
      method: "POST",
      keepalive: true,
      credentials: "include",
      headers: { "Content-Type": "application/json", [CLIENT_HEADER]: CLIENT_NAME },
      body: JSON.stringify({ events: batch }),
    }).catch((err: unknown) => console.warn("Could not send usage events", err));
  }
}

/** For tests: what is queued, and a clean slate. */
export function queuedForTests(): readonly Queued[] {
  return waiting;
}

export function resetReportingForTests(): void {
  waiting = [];
  wanted = "unknown";
  started = false;
  asking = null;
  askFailed = false;
  if (timer !== null) clearTimeout(timer);
  timer = null;
  window.removeEventListener("pagehide", sendBeforeLeaving);
  document.removeEventListener("visibilitychange", onHidden);
}
