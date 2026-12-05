import { randomUUID } from 'node:crypto';
import { BrowserWindow, session as electronSession } from 'electron';
import { DEVTOOLS_ENABLED } from '@main/app/devtools';
import { log } from '@main/lib/logger';
import { registerServerPageLinkHandlers, requestExternalLinkOpen } from '@main/utils/externalLinks';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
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

/**
 * WorkOS AuthKit's hosted sign-in in a window of Console's own, kept to the
 * pages `AuthKitNavigationPolicy` allows. A provider the person picks there
 * is not loaded: the window closes and `toBrowser` is told where to start the
 * sign-in again in the system browser.
 *
 * The window has a session of its own, in memory and new for each attempt, so
 * nothing of one sign-in is left for the next or for another server; no
 * preload and no Node, so the page reaches nothing of Console's; and the
 * permission policy every session gets (`web-security.ts`).
 */
export function authKitWindowPage(
  server: SwitchServer,
  serverOrigins: readonly string[],
  toBrowser: (handOff: BrowserHandOff) => void
): SignInPage {
  let win: BrowserWindow | null = null;
  return {
    open: async (startUrl, handoffUrl, cancel) => {
      const partition = `switch-authkit:${server.id}:${randomUUID()}`;
      const ses = electronSession.fromPartition(partition, { cache: false });
      ses.on('will-download', (event) => event.preventDefault());
      const opened = new BrowserWindow({
        width: 480,
        height: 720,
        title: `Sign in to ${server.name}`,
        autoHideMenuBar: true,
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
      win = opened;
      const contents = opened.webContents;
      // Its refusals of other schemes in any frame stand; the window-open
      // handler is replaced below.
      registerServerPageLinkHandlers(contents);
      const policy = new AuthKitNavigationPolicy(serverOrigins, startUrl, handoffUrl);
      let handedOff = false;
      // The window's requests to the server say they are Console's, as every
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
          log.warn('switch-servers: the AuthKit sign-in window refused a page', {
            server: server.id,
            url,
          });
          return;
        }
        if (handedOff) return;
        handedOff = true;
        log.info('switch-servers: AuthKit sign-in goes on in the browser', {
          event: 'authkit_window_hand_off',
          server: server.id,
          provider: decision.handOff.provider ?? 'authkit',
          host: decision.handOff.host,
        });
        toBrowser(decision.handOff);
        cancel();
      };

      contents.on('will-navigate', (event) => {
        apply(policy.decide(event.url, 'navigate'), event.url, () => event.preventDefault());
      });
      contents.on('will-redirect', (event) => {
        if (!event.isMainFrame) return;
        apply(policy.decide(event.url, 'redirect'), event.url, () => event.preventDefault());
      });
      contents.setWindowOpenHandler(({ url }) => {
        const decision = policy.windowOpen(url);
        if (decision.kind === 'link') requestExternalLinkOpen(url);
        else apply(decision, url, () => {});
        return { action: 'deny' };
      });
      opened.on('closed', () => {
        win = null;
        cancel();
      });

      try {
        await opened.loadURL(startUrl);
      } catch (cause) {
        // Cancelled by the policy, or by the window closing, which say so themselves.
        if (wasAborted(cause) || opened.isDestroyed()) return;
        throw cause;
      }
    },
    // Put away on the next turn: the sign-in can settle inside one of the
    // window's own navigation events.
    close: () => {
      const closing = win;
      win = null;
      if (closing !== null)
        setImmediate(() => {
          if (!closing.isDestroyed()) closing.destroy();
        });
    },
  };
}
