import { randomUUID } from 'node:crypto';
import { session as electronSession, WebContentsView, type BrowserWindow } from 'electron';
import { DEVTOOLS_ENABLED } from '@main/app/devtools';
import { getMainWindow } from '@main/app/window';
import { log } from '@main/lib/logger';
import { registerServerPageLinkHandlers, requestExternalLinkOpen } from '@main/utils/externalLinks';
import type { SignInViewBounds, SwitchServer } from '@shared/core/switch-servers/switch-servers';
import {
  AuthKitNavigationPolicy,
  type AuthKitNavigation,
  type BrowserHandOff,
} from './authkit-navigation';
import { CLIENT_HEADERS } from './client-header';

/** Where a sign-in handed back to this computer shows its first page. */
export type SignInPage = {
  /**
   * Show `startUrl`, which hands the sign-in back to `handoffUrl`. Rejects
   * when the page cannot be shown. `cancel` gives the sign-in up, for a page
   * the person can close.
   */
  open: (startUrl: string, handoffUrl: string, cancel: () => void) => Promise<void>;
  /** The sign-in has settled: put the page away. */
  close: () => void;
};

/** Chromium's code for a navigation that was cancelled, here by the policy. */
const ABORTED = 'ERR_ABORTED';

function wasAborted(cause: unknown): boolean {
  return (
    typeof cause === 'object' && cause !== null && (cause as { code?: unknown }).code === ABORTED
  );
}

/** The sign-in page on screen for each server, and the window it is in. */
const shown = new Map<string, { view: WebContentsView; host: BrowserWindow }>();

/**
 * `bounds`, which the app's page measures in its own pixels, as the window
 * counts them: its page may be zoomed.
 */
function inWindow(host: BrowserWindow, bounds: SignInViewBounds): Electron.Rectangle {
  const zoom = host.webContents.getZoomFactor();
  return {
    x: Math.round(bounds.x * zoom),
    y: Math.round(bounds.y * zoom),
    width: Math.round(bounds.width * zoom),
    height: Math.round(bounds.height * zoom),
  };
}

/** Moves the sign-in page shown for `serverId` to where the app's page now has room for it. */
export function moveAuthKitView(serverId: string, bounds: SignInViewBounds): void {
  const on = shown.get(serverId);
  if (on !== undefined && !on.host.isDestroyed()) on.view.setBounds(inWindow(on.host, bounds));
}

/**
 * WorkOS AuthKit's hosted sign-in inside Console's window, over the place the
 * app's own page keeps for it, which is the whole of it (`bounds`, moved with `moveAuthKitView`), kept
 * to the pages `AuthKitNavigationPolicy` allows. A provider the person picks
 * there is not loaded: the page is taken away and `toBrowser` is told where to
 * start the sign-in again in the system browser.
 *
 * The page has a session of its own, in memory and new for each attempt, so
 * nothing of one sign-in is left for the next or for another server; no
 * preload and no Node, so the page reaches nothing of Console's; and the
 * permission policy every session gets (`web-security.ts`).
 */
export function authKitViewPage(
  server: SwitchServer,
  serverOrigins: readonly string[],
  bounds: SignInViewBounds,
  toBrowser: (handOff: BrowserHandOff) => void
): SignInPage {
  let putAway: (() => void) | null = null;
  return {
    open: async (startUrl, handoffUrl, cancel) => {
      const host = getMainWindow();
      if (host === null || host.isDestroyed())
        throw new Error('Switch Console has no window to show the sign-in page in.');
      const partition = `switch-authkit:${server.id}:${randomUUID()}`;
      const ses = electronSession.fromPartition(partition, { cache: false });
      ses.on('will-download', (event) => event.preventDefault());
      const view = new WebContentsView({
        webPreferences: {
          partition,
          nodeIntegration: false,
          contextIsolation: true,
          sandbox: true,
          webviewTag: false,
          navigateOnDragDrop: false,
          safeDialogs: true,
          devTools: DEVTOOLS_ENABLED,
        },
      });
      const contents = view.webContents;
      // The app's page reloading or its process dying leaves nothing to put
      // the sign-in page away: it goes with the page that asked for it.
      const hostGone = () => cancel();
      host.webContents.on('did-navigate', hostGone);
      host.webContents.on('render-process-gone', hostGone);
      const on = { view, host };
      putAway = () => {
        if (shown.get(server.id) === on) shown.delete(server.id);
        if (host.isDestroyed()) return;
        host.webContents.off('did-navigate', hostGone);
        host.webContents.off('render-process-gone', hostGone);
        host.contentView.removeChildView(view);
        if (!contents.isDestroyed()) contents.close();
      };
      view.setBounds(inWindow(host, bounds));
      host.contentView.addChildView(view);
      shown.set(server.id, on);

      // Its refusals of other schemes in any frame stand; the window-open
      // handler is replaced below.
      registerServerPageLinkHandlers(contents);
      const policy = new AuthKitNavigationPolicy(serverOrigins, startUrl, handoffUrl);
      let handedOff = false;
      // The page's requests to the server say they are Console's, as every
      // other request this app makes to it does; WorkOS's are left alone.
      ses.webRequest.onBeforeSendHeaders((details, callback) => {
        callback({
          requestHeaders: policy.isServer(details.url)
            ? { ...details.requestHeaders, ...CLIENT_HEADERS }
            : details.requestHeaders,
        });
      });

      const apply = (decision: AuthKitNavigation, url: string, preventDefault: () => void) => {
        if (decision.kind === 'allow') return;
        preventDefault();
        if (decision.kind === 'block') {
          log.warn('switch-servers: the AuthKit sign-in page refused a page', {
            server: server.id,
            url,
          });
          return;
        }
        if (handedOff) return;
        handedOff = true;
        log.info('switch-servers: AuthKit sign-in goes on in the browser', {
          event: 'authkit_view_hand_off',
          server: server.id,
          provider: decision.handOff.provider ?? 'authkit',
          host: decision.handOff.host,
        });
        toBrowser(decision.handOff);
        cancel();
      };

      contents.on('will-navigate', (event, url = event.url) => {
        apply(policy.decide(url, 'navigate'), url, () => event.preventDefault());
      });
      contents.on(
        'will-redirect',
        (event, url = event.url, _isInPlace, isMainFrame = event.isMainFrame ?? true) => {
          if (!isMainFrame) return;
          apply(policy.decide(url, 'redirect'), url, () => event.preventDefault());
        }
      );
      contents.setWindowOpenHandler(({ url }) => {
        const decision = policy.windowOpen(url);
        if (decision.kind === 'link') requestExternalLinkOpen(url);
        else apply(decision, url, () => {});
        return { action: 'deny' };
      });

      // The page fills the window and has no way out of its own: Escape is it.
      contents.on('before-input-event', (event, input) => {
        if (input.type !== 'keyDown' || input.key !== 'Escape') return;
        event.preventDefault();
        cancel();
      });

      try {
        await contents.loadURL(startUrl);
      } catch (cause) {
        // Cancelled by the policy, or by the page being put away, which say so themselves.
        if (wasAborted(cause) || contents.isDestroyed()) return;
        throw cause;
      }
      // So the address can be typed straight away, without a click on the form first.
      if (!contents.isDestroyed()) contents.focus();
    },
    // Put away on the next turn: the sign-in can settle inside one of the
    // page's own navigation events.
    close: () => {
      const closing = putAway;
      putAway = null;
      if (closing !== null) setImmediate(closing);
    },
  };
}
