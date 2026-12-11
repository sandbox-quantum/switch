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
  /** When the visit it belongs to began (`visitStart`). */
  visit: number;
}

/** How long a tab may sit unused before its next event starts a new visit. */
export const VISIT_IDLE_MS = 30 * 60_000;
const VISIT_KEY = "switch.telemetry.visit";

/**
 * When this tab's visit began, in epoch milliseconds: sent with its events
 * as `session_id` (the server sends it on as `flint.session_id`, as Switch
 * Console sends its own), so a visit's events can be grouped. A time and
 * nothing else; kept in the tab's own storage, so a reload carries on the
 * visit and another tab has its own, and started again after
 * `VISIT_IDLE_MS` without an event.
 */
function visitStart(now: number): number {
  let start = now;
  try {
    const kept: unknown = JSON.parse(sessionStorage.getItem(VISIT_KEY) ?? "null");
    if (
      kept &&
      typeof kept === "object" &&
      "start" in kept &&
      "last" in kept &&
      typeof kept.start === "number" &&
      typeof kept.last === "number" &&
      now - kept.last < VISIT_IDLE_MS
    )
      start = kept.start;
    sessionStorage.setItem(VISIT_KEY, JSON.stringify({ start, last: now }));
  } catch {
    // Storage refused (a private window, a full quota): each event is then
    // its own visit's start, which is wrong but harmless.
  }
  return start;
}

/** How long the browser's id lasts before it is replaced with a new one. */
export const BROWSER_ID_DAYS = 30;
const BROWSER_KEY = "switch.telemetry.browser";

/**
 * This browser's id for usage events, made at random and kept for
 * `BROWSER_ID_DAYS`, then replaced: sent with its events as `browser_id`,
 * which the server sends on only as a keyed hash. Someone who has not signed
 * in is then one visitor rather than part of the server, and once they sign
 * in their events carry it beside their account, so what they did before
 * joins it. Null where storage is refused: the events go without one.
 */
export function browserId(now: number = Date.now()): string | null {
  try {
    const kept: unknown = JSON.parse(localStorage.getItem(BROWSER_KEY) ?? "null");
    if (
      kept &&
      typeof kept === "object" &&
      "id" in kept &&
      "made" in kept &&
      typeof kept.id === "string" &&
      typeof kept.made === "number" &&
      now - kept.made < BROWSER_ID_DAYS * 86_400_000
    )
      return kept.id;
    const id = crypto.randomUUID();
    localStorage.setItem(BROWSER_KEY, JSON.stringify({ id, made: now }));
    return id;
  } catch {
    return null;
  }
}

type Wanted = "unknown" | "yes" | "no";

let waiting: Queued[] = [];
let wanted: Wanted = "unknown";
let started = false;
let asking: Promise<void> | null = null;
let timer: ReturnType<typeof setTimeout> | null = null;
let askFailed = false;
/** Posts that failed in a row, for backing off while the server is away. */
let failures = 0;

/** The longest a failed post waits before trying again. */
export const MAX_RETRY_MS = 60_000;

/** Report one event. Never throws. */
export function report<E extends WebEventName>(name: E, properties: WebEventProperties<E>): void {
  try {
    if (wanted === "no") return;
    waiting.push({
      name,
      properties: { ...(properties as Record<string, string>) },
      visit: visitStart(Date.now()),
    });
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

/** Start sending: once, when the dashboard starts. Asks at once whether the
 * server wants usage, so what a page reports just before it navigates away
 * (accepting an invitation reloads the page) is not lost for not knowing. */
export function startReporting(): void {
  if (started) return;
  started = true;
  window.addEventListener("pagehide", sendBeforeLeaving);
  document.addEventListener("visibilitychange", onHidden);
  if (wanted === "unknown") void askWhetherWanted();
  schedule();
}

function schedule(): void {
  if (!started || timer !== null || waiting.length === 0) return;
  const delay = failures === 0 ? FLUSH_MS : Math.min(FLUSH_MS * 2 ** failures, MAX_RETRY_MS);
  timer = setTimeout(() => {
    timer = null;
    void flush();
  }, delay);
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

/** What is waiting, in posts the server takes: at most `MAX_BATCH` each, and
 * each of one visit, as a post names the one visit its events belong to. */
function take(): Queued[][] {
  const batches: Queued[][] = [];
  for (const event of waiting) {
    const last = batches.at(-1);
    if (last && last.length < MAX_BATCH && last[0]!.visit === event.visit) last.push(event);
    else batches.push([event]);
  }
  waiting = [];
  return batches;
}

function body(batch: Queued[]): string {
  const browser = browserId();
  return JSON.stringify({
    events: batch.map(({ name, properties }) => ({ name, properties })),
    session_id: batch[0]!.visit,
    ...(browser === null ? {} : { browser_id: browser }),
  });
}

/** Post what is waiting. Exported for tests. */
export async function flush(): Promise<void> {
  try {
    if (wanted === "unknown") await askWhetherWanted();
    if (wanted !== "yes") return;
    const batches = take();
    for (const [index, batch] of batches.entries()) {
      if (await post(batch)) continue;
      // Kept for the next try, ahead of anything reported since, and the
      // tries spaced out while the server stays away.
      putBack(batches.slice(index));
      failures += 1;
      return;
    }
    failures = 0;
  } catch (err) {
    console.warn("Could not send usage events", err);
  } finally {
    schedule();
  }
}

/** Return unsent batches to the front of the queue, within its bound. */
function putBack(batches: Queued[][]): void {
  waiting = [...batches.flat(), ...waiting];
  if (waiting.length > MAX_WAITING) waiting = waiting.slice(0, MAX_WAITING);
}

/** Post one batch. False when it should be tried again: no answer, too many
 * sent, or the server failing. A refusal (400) is the dashboard's mistake,
 * warned about and dropped, as trying again would only be refused again. */
async function post(batch: Queued[]): Promise<boolean> {
  let res: Response;
  try {
    res = await gatewayFetch(ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body(batch),
    });
  } catch (err) {
    console.warn("Could not send usage events; trying again later", err);
    return false;
  }
  if (res.ok) return true;
  const detail: unknown = await res
    .json()
    .then((body: unknown) => (body && typeof body === "object" && "detail" in body ? body.detail : null))
    .catch(() => null);
  const retry = res.status === 429 || res.status >= 500;
  console.warn(
    res.status === 400
      ? "Switch refused usage events the dashboard should not have sent"
      : `Switch did not take usage events (${res.status})${retry ? "; trying again later" : ""}`,
    detail,
  );
  return !retry;
}

/** The page is going away: what is waiting goes now, in requests the
 * browser finishes after the page has gone. */
function sendBeforeLeaving(): void {
  // Sent while it is still unknown whether the server wants them, too: the
  // page may not get another chance, and a server that reports nothing
  // discards what it is sent.
  if (wanted === "no" || waiting.length === 0) return;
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
      body: body(batch),
    }).catch((err: unknown) => console.warn("Could not send usage events", err));
  }
}

/** For tests: what is queued, and a clean slate. */
export function queuedForTests(): readonly Pick<Queued, "name" | "properties">[] {
  return waiting.map(({ name, properties }) => ({ name, properties }));
}

export function resetReportingForTests(): void {
  sessionStorage.removeItem(VISIT_KEY);
  localStorage.removeItem(BROWSER_KEY);
  waiting = [];
  wanted = "unknown";
  started = false;
  asking = null;
  askFailed = false;
  failures = 0;
  if (timer !== null) clearTimeout(timer);
  timer = null;
  window.removeEventListener("pagehide", sendBeforeLeaving);
  document.removeEventListener("visibilitychange", onHidden);
}
