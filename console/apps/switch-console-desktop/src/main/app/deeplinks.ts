import { resolve } from 'node:path';
import { CONSOLE_LINK_PREFIX } from '@switch-console/chat-ui/model/console-links';
import { app } from 'electron';
import { OWN_DEEPLINK_SCHEME } from '@shared/app-identity';
import { consoleDeeplinkChannel } from '@shared/core/deeplinks/console-link-events';
import { sessionDeeplinkChannel } from '@shared/core/switch-rooms/switchRoomEvents';
import { events } from '../lib/events';
import { log } from '../lib/logger';
import { focusMainWindow, getMainWindow } from './window';

/**
 * Custom URL scheme Switch Console registers with the OS. Matches the scheme the
 * Switch gateway builds (`switch_core.deeplinks.SWITCHDASH_SCHEME`): a click on
 * an https `/dl/...` link bounces here as `switchdash://session?…` and the OS
 * launches (or focuses) this app with that URL.
 */
export const DEEPLINK_SCHEME = 'switchdash';

/**
 * Every scheme this build answers: the shared one above, and this build's own
 * (`OWN_DEEPLINK_SCHEME`), which is the same on stable. Canary and dev builds
 * make the links they hand themselves on their own scheme, so a sign-in a
 * canary started in the browser comes back to the canary, not to a stable
 * install that also claims `switchdash`.
 */
const SCHEMES = [...new Set([DEEPLINK_SCHEME, OWN_DEEPLINK_SCHEME])];

/** Whether `url` is a link this build answers, on either of its schemes. */
export function isAppDeeplink(url: string): boolean {
  return SCHEMES.some((scheme) => url.startsWith(`${scheme}://`));
}

/** The same link on the shared scheme, which is the only one the routing below reads. */
function onSharedScheme(url: string): string {
  const own = `${OWN_DEEPLINK_SCHEME}://`;
  return url.startsWith(own) ? `${DEEPLINK_SCHEME}://${url.slice(own.length)}` : url;
}

/**
 * Opt-in env var to let an un-packaged dev build claim the `switchdash://` OS
 * handler, and its own `switchdash-dev://` with it. Off by default: registering in dev points the scheme at the bare
 * Electron binary and that registration persists in the OS (macOS Launch
 * Services) after the dev process exits, hijacking deeplinks from the installed
 * app. Set to `1` only when you specifically want to test deeplinks against the
 * dev build (and run `pnpm run deeplink:reset` afterwards to hand the scheme
 * back to the installed app).
 *
 * To test a link against one dev build, aim it at that build's Electron,
 * which needs no registration at all:
 * `open -a <checkout>/console/node_modules/electron/dist/Electron.app 'switchdash://…'`.
 * With several checkouts registered, the OS picks any of them, and
 * `deeplink:reset` only unregisters the checkout it runs in.
 */
const DEV_REGISTER_DEEPLINK_ENV = 'SWITCHDASH_REGISTER_DEEPLINK';

type ParsedDeeplink = {
  server: string;
  agentId: string;
  roomId: string;
  /** Shared session id; present on links from current Switch Console builds and
   * preferred for resolution (works on any client). Empty for older links. */
  sessionId: string;
};

// A deeplink that arrived before the renderer was ready (cold start). Flushed
// once the window finishes loading; see flushPendingDeeplink.
let pending: ParsedDeeplink | null = null;
// The same, for a link to a Console page.
let pendingPage: string | null = null;

function parseSessionDeeplink(rawUrl: string): ParsedDeeplink | null {
  let url: URL;
  try {
    url = new URL(rawUrl);
  } catch {
    log.warn('deeplink: could not parse url', { rawUrl });
    return null;
  }
  if (url.protocol !== `${DEEPLINK_SCHEME}:`) return null;
  if (url.hostname !== 'session') {
    log.warn('deeplink: unsupported target', { host: url.hostname });
    return null;
  }
  const server = url.searchParams.get('server') ?? '';
  const agentId = url.searchParams.get('agent') ?? '';
  const roomId = url.searchParams.get('room') ?? '';
  const sessionId = url.searchParams.get('session') ?? '';
  if (!server || !agentId || !roomId) {
    log.warn('deeplink: missing server/agent/room', { rawUrl });
    return null;
  }
  return { server, agentId, roomId, sessionId };
}

/** Deeplink target that only brings the app forward: where a sign-in in the browser hands back. */
const FOCUS_TARGET = 'focus';

/**
 * Bring the window in front of whatever has focus, as after a sign-in that
 * finished in the browser. macOS only lets an app that is not frontmost do so
 * when it asks to steal focus; Windows may still only flash it in the taskbar,
 * which is what `appReturnUrl` is for.
 */
export function bringToFront(): void {
  if (process.platform === 'darwin') app.focus({ steal: true });
  focusMainWindow();
}

/**
 * The link a browser page can open to put the person back in this app, or
 * null when this build is not the scheme's handler — an un-packaged dev build
 * that did not opt in — and the link would open nothing, or something else.
 */
export function appReturnUrl(): string | null {
  if (!app.isPackaged && process.env[DEV_REGISTER_DEEPLINK_ENV] !== '1') return null;
  return `${OWN_DEEPLINK_SCHEME}://${FOCUS_TARGET}`;
}

/** Parse, focus the app, and hand the deeplink to the renderer (or buffer it
 * when the renderer isn't up yet). */
export function handleDeeplinkUrl(url: string): void {
  const rawUrl = onSharedScheme(url);
  if (
    rawUrl === `${DEEPLINK_SCHEME}://${FOCUS_TARGET}` ||
    rawUrl === `${DEEPLINK_SCHEME}://${FOCUS_TARGET}/`
  ) {
    focusMainWindow();
    return;
  }
  if (rawUrl.startsWith(CONSOLE_LINK_PREFIX)) {
    focusMainWindow();
    const win = getMainWindow();
    if (win && !win.webContents.isLoading()) {
      events.emit(consoleDeeplinkChannel, { url: rawUrl, coldStart: false });
    } else {
      pendingPage = rawUrl;
    }
    return;
  }
  const parsed = parseSessionDeeplink(rawUrl);
  if (!parsed) return;
  focusMainWindow();
  const win = getMainWindow();
  if (win && !win.webContents.isLoading()) {
    events.emit(sessionDeeplinkChannel, { ...parsed, coldStart: false });
  } else {
    // Buffered because there is no window yet — which is what a cold start is.
    pending = parsed;
  }
}

/** Emit any deeplink buffered during a cold start, once the window has loaded. */
export function flushPendingDeeplink(): void {
  if (pendingPage !== null) {
    events.emit(consoleDeeplinkChannel, { url: pendingPage, coldStart: true });
    pendingPage = null;
  }
  if (pending === null) return;
  events.emit(sessionDeeplinkChannel, { ...pending, coldStart: true });
  pending = null;
}

/** Pull a deeplink arg out of a process argv list (Windows/Linux pass the
 * deeplink as a launch argument rather than via the open-url event). */
export function deeplinkFromArgv(argv: string[]): string | undefined {
  return argv.find(isAppDeeplink);
}

/**
 * Become the handler of this build's schemes, in a packaged build.
 *
 * Its own scheme is always claimed. On stable that is `switchdash` itself,
 * reclaimed on every launch as it always was. A canary or dev build claims
 * `switchdash` only while no other app handles it: taking it from a stable
 * install alongside would send the links stable makes for itself to the
 * canary, which is the mix-up the separate scheme exists to end.
 */
function claimSchemes(): void {
  for (const scheme of SCHEMES) {
    if (app.isDefaultProtocolClient(scheme)) continue;
    const shared = scheme === DEEPLINK_SCHEME && scheme !== OWN_DEEPLINK_SCHEME;
    if (shared && app.getApplicationNameForProtocol(`${scheme}://`) !== '') continue;
    if (!app.setAsDefaultProtocolClient(scheme)) {
      log.warn('deeplink: failed to register as default protocol client', { scheme });
    }
  }
}

/**
 * Register this build's schemes and wire the OS entry points:
 * - macOS delivers deeplinks via the `open-url` event (running or cold start).
 * - Windows/Linux deliver them as a process argument: on first launch in
 *   `process.argv`, and for an already-running instance via `second-instance`.
 */
export function setupDeeplinks(): void {
  // In a packaged build the OS registers the scheme from Info.plist
  // (electron-builder `protocols`). An un-packaged dev build only becomes the
  // handler via this runtime call — but doing so hijacks the scheme from the
  // installed app and the registration outlives the dev process, so it is
  // gated behind an explicit opt-in (see DEV_REGISTER_DEEPLINK_ENV). When opted
  // in, point the registration at the app entry rather than the bare Electron
  // binary — otherwise the OS launches Electron with no app (the welcome screen).
  if (!app.isPackaged) {
    if (process.env[DEV_REGISTER_DEEPLINK_ENV] === '1' && process.argv.length >= 2) {
      for (const scheme of SCHEMES) {
        app.setAsDefaultProtocolClient(scheme, process.execPath, [resolve(process.argv[1])]);
      }
    }
  } else {
    claimSchemes();
  }

  app.on('open-url', (event, url) => {
    event.preventDefault();
    handleDeeplinkUrl(url);
  });

  app.on('second-instance', (_event, argv) => {
    const url = deeplinkFromArgv(argv);
    if (url) handleDeeplinkUrl(url);
  });

  const initial = deeplinkFromArgv(process.argv);
  if (initial) handleDeeplinkUrl(initial);
}
