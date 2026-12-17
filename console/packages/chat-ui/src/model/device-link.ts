import type { LinkedAccount } from '../contracts/switch-servers';

/**
 * The words a platform linked as a device needs, where they cannot be generic:
 * what the phone's menus are called, and how its owner confirms. A platform
 * not listed is described in general terms under its own name.
 */
export type DeviceLinkCopy = {
  /** Why the account must be one kept for the team, said before the code is shown. */
  dedicatedAccount: string;
  /** Where on the phone the code is scanned. */
  scanSteps: string;
  /** How the phone's owner sends the confirmation code. */
  confirmSteps: string;
  /** How to link the person's own account once the connection is made. */
  linkYourAccount: string;
};

const DEVICE_LINK_COPY: Record<string, DeviceLinkCopy> = {
  signal: {
    dedicatedAccount:
      'Use a Signal account just for Switch: a spare number, or an account created without a phone number. Not anyone’s personal Signal. Switch sees every message sent to that account, and leaves every group a teammate didn’t add it to.',
    scanSteps:
      'On the phone with your team’s Switch account: Settings → Linked devices → Link new device.',
    confirmSteps: 'Send this code to Note to Self in Signal on that phone:',
    linkYourAccount:
      'Next, link your own Signal account: send the team’s Switch account a message from your own Signal, then link your account from this app’s menu.',
  },
};

export function deviceLinkCopy(platform: string, label: string): DeviceLinkCopy {
  return (
    DEVICE_LINK_COPY[platform] ?? {
      dedicatedAccount: `Use a ${label} account kept for your team, not anyone’s personal one. Switch receives every message sent to the account you link.`,
      scanSteps: `On the phone that holds that ${label} account, open its linked devices, choose to link a new device, and scan this code.`,
      confirmSteps: `Send this code to yourself in ${label} on that phone:`,
      linkYourAccount: `Next, link your own ${label} account: send the new account a message from your own, then link your account from this app’s menu.`,
    }
  );
}

/**
 * How to name a linked account: by its number, or, for an account created
 * without one, by the platform and the start of its ACI.
 */
export function linkedAccountName(account: LinkedAccount, label: string): string {
  return account.number ?? `${label} account ${account.aci.slice(0, 8)}`;
}

/** How often an app reads its connections again after a link dialog closed while one was starting. */
export const STARTING_REREAD_GAP_MS = 10_000;

/** How many times it does: about a minute in all. */
export const STARTING_REREADS = 6;

/**
 * Calls `read` every few seconds for about a minute. A linked phone's
 * connection can still be starting when its dialog closes, and nothing on
 * screen watches for it then, so the app reads its connections again until
 * the connection has had time to show up with its code. Returns a stop.
 */
export function rereadWhileStarting(read: () => void): () => void {
  let reads = 0;
  const timer = setInterval(() => {
    reads += 1;
    if (reads >= STARTING_REREADS) clearInterval(timer);
    read();
  }, STARTING_REREAD_GAP_MS);
  return () => clearInterval(timer);
}

/** Whole seconds from `now` until `iso`, never below zero; zero for a time that does not parse. */
export function secondsUntil(iso: string, now: number): number {
  const at = Date.parse(iso);
  if (Number.isNaN(at)) return 0;
  return Math.max(0, Math.ceil((at - now) / 1000));
}

/** `m:ss`, as a countdown shows it. */
export function countdown(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, '0')}`;
}

/**
 * The server's QR code as an image address. Drawn through an image rather than
 * put into the page, so nothing in the markup can run: an `<img>` never runs a
 * script an SVG carries, nor fetches what it references.
 */
export function svgImageSource(svg: string): string {
  const bytes = new TextEncoder().encode(svg);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return `data:image/svg+xml;base64,${btoa(binary)}`;
}
