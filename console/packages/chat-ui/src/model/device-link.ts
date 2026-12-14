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
      'Use a Signal number kept for your team, on a phone your team keeps, not anyone’s personal Signal. Switch receives every message sent to the number you link and answers the people who write to it.',
    scanSteps:
      'On the phone with your team’s Signal number: Settings → Linked devices → Link new device, then scan this code.',
    confirmSteps: 'Send this code to Note to Self in Signal on that phone:',
    linkYourAccount:
      'Next, link your own Signal account: send the team’s number a message from your own Signal, then link your account from this app’s menu.',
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
