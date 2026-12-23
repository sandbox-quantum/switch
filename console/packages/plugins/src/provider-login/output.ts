/**
 * Reading what a provider CLI's own sign-in command writes: the page to sign
 * in on, a code to type there, whether it waits for one pasted back, and the
 * login it ends with. Shared by Switch Console, which runs the command on
 * this computer, and the agent controller, which runs it on its machine for
 * a browser sign-in started from Switch.
 */

const URL_PATTERN = /https?:\/\/[^\s"'<>)\]]+/g;
/** Punctuation that ends a sentence around a link rather than belonging to it. */
const TRAILING_PUNCTUATION = /[.,;:!?]+$/;
/** This computer's own addresses: a CLI's callback server, which is no page to sign in on. */
const LOOPBACK_HOST = /^(localhost|127\.\d+\.\d+\.\d+|\[::1\])$/i;

/**
 * The sign-in pages a command printed, in order and without repeats. Codex,
 * for one, also prints the local server its browser round trip calls back to,
 * which is left out, as is the full stop a sentence ends a link with.
 */
export function linksIn(lines: readonly string[]): string[] {
  const seen = new Set<string>();
  for (const line of lines)
    for (const match of line.matchAll(URL_PATTERN)) {
      const link = match[0].replace(TRAILING_PUNCTUATION, '');
      let host: string;
      try {
        host = new URL(link).hostname;
      } catch {
        continue;
      }
      if (!LOOPBACK_HOST.test(host)) seen.add(link);
    }
  return [...seen];
}

/**
 * Whether an authorize link sends the browser back to a callback server on
 * the computer the command runs on. Such a link works only in a browser on
 * that same computer, so a sign-in run for someone elsewhere skips it.
 */
export function callsBackHere(link: string): boolean {
  let redirect: string | null;
  try {
    redirect = new URL(link).searchParams.get('redirect_uri');
  } catch {
    return false;
  }
  if (!redirect) return false;
  try {
    return LOOPBACK_HOST.test(new URL(redirect).hostname);
  } catch {
    return false;
  }
}

const ASKS_FOR_CODE = /paste (the )?(authentication |authorization |auth )?code/i;
/** An authorize link for the flow that ends on a page showing a code to paste. */
const CODE_FLOW_LINK = /[?&]code=true(&|$)/;

/**
 * Whether the command may wait for a code typed in. Claude Code's sign-in
 * page can end by showing one to paste, when its callback to this computer did
 * not happen; it asks with a prompt that ends no line (so it arrives only once
 * the code is sent), after printing the link for that flow. Antigravity's
 * `agy acp --login` always asks for one.
 */
export function asksForCode(lines: readonly string[]): boolean {
  return (
    lines.some((line) => ASKS_FOR_CODE.test(line)) ||
    linksIn(lines).some((link) => CODE_FLOW_LINK.test(link))
  );
}

/** An OSC 8 hyperlink's opening, whose target is kept: it is whole however the text wraps. */
const HYPERLINK = /\x1b\]8;[^;\x07\x1b]*;([^\x07\x1b]*)(?:\x07|\x1b\\)/g;
const OTHER_OSC = /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g;
/** Moving the cursor right or to a column: a gap between words in a TUI's frame. */
const CURSOR_ACROSS = /\x1b\[\d*[CG]/g;
const OTHER_CSI = /\x1b\[[0-?]*[ -/]*[@-~]/g;
const OTHER_ESCAPE = /\x1b[@-_78]/g;

/**
 * What a terminal shows of `raw`: escape sequences dropped, the cursor moves
 * a TUI lays words out with read as spaces, and a hyperlink's target kept
 * beside its text.
 */
export function terminalText(raw: string): string {
  return raw
    .replace(HYPERLINK, (_all, target: string) => (target ? ` ${target} ` : ' '))
    .replace(OTHER_OSC, '')
    .replace(CURSOR_ACROSS, ' ')
    .replace(OTHER_CSI, '')
    .replace(OTHER_ESCAPE, '');
}

/** `text` in lines, however the terminal ended them. */
export function linesOf(text: string): string[] {
  return text.split(/\r\n|\r|\n/);
}

/** A device code as Codex and OpenCode show one to type on its page: `ABCD-12345`. */
const DEVICE_CODE = /\b[A-Z0-9]{4,}-[A-Z0-9]{4,}\b/;

/**
 * The one-time code a device sign-in prints to type on its page, or null.
 * Read beside a link as well as on a line of its own (Copilot's "visit <link>
 * and enter code ABCD-1234"), but never from inside one, whose query can
 * carry it or something like it. A code on a line with no link wins, as it
 * always has (Codex's, OpenCode's, Kiro's); one beside a link is read only
 * where no line has one alone.
 */
export function deviceCodeIn(lines: readonly string[]): string | null {
  for (const line of lines) {
    if (/https?:\/\//.test(line)) continue;
    const match = DEVICE_CODE.exec(line);
    if (match) return match[0];
  }
  for (const line of lines) {
    const match = DEVICE_CODE.exec(line.replace(URL_PATTERN, ' '));
    if (match) return match[0];
  }
  return null;
}

/**
 * A code a device sign-in names with a label of its own, whatever its shape:
 * Kiro's `Code: …` (Builder ID, Identity Center) and `And confirm the code:
 * …` (Google and GitHub, 3.10.0), for a code `deviceCodeIn` would not take
 * for one. Null where no line labels one.
 */
export function labelledCodeIn(lines: readonly string[]): string | null {
  for (const line of lines) {
    const match = /(?:^|\s)(?:confirm the code|code):\s*([A-Za-z0-9][A-Za-z0-9-]{3,63})\s*$/i.exec(
      line.trim()
    );
    if (match) return match[1]!;
  }
  return null;
}

/** A long-lived token `claude setup-token` prints once the sign-in is done. */
const SETUP_TOKEN = /sk-ant-oat\d+-[A-Za-z0-9_-]{20,}/g;

/** The setup token in `text`, the last one printed, or null. */
export function setupTokenIn(text: string): string | null {
  const found = text.match(SETUP_TOKEN);
  return found ? found[found.length - 1]! : null;
}

/** GitHub refused the request for a device code: Copilot CLI 1.0.124's first try, now and then. */
const DEVICE_CODE_REFUSED = /Failed to request device code: Bad Request/i;
/** Copilot CLI signed in but kept no token: no keychain it could use, and plain text not allowed. */
const TOKEN_NOT_SAVED = /Login succeeded, but the token was not saved/i;

/**
 * What a sign-in's output says went wrong that its exit code may not:
 *
 * - `retry`: GitHub refused the request for a device code ("Failed to
 *   request device code: Bad Request"). Copilot CLI 1.0.124 gets this on a
 *   first try now and then, and the same command run again works, so it is
 *   run once more.
 * - `token-not-saved`: the person signed in, but the CLI kept no token
 *   ("Login succeeded, but the token was not saved"): Copilot CLI found no
 *   system keychain it could use (the keychain prompt was cancelled, or there
 *   is none, as on a headless Linux machine) and was not allowed to keep it
 *   in plain text. It exits 0 all the same, and is still signed out.
 *
 * Null when it says neither.
 */
export function signInSnag(lines: readonly string[]): 'retry' | 'token-not-saved' | null {
  if (lines.some((line) => TOKEN_NOT_SAVED.test(line))) return 'token-not-saved';
  if (lines.some((line) => DEVICE_CODE_REFUSED.test(line))) return 'retry';
  return null;
}

/** What a person is told when `name`'s sign-in kept no token (`signInSnag`'s `token-not-saved`). */
export function tokenNotSavedMessage(name: string): string {
  return `${name} signed you in but could not keep the login: it found no system keychain it could use. If a keychain prompt appeared, sign in again and allow it. Or give it a token instead.`;
}

/** Meta's words when an account with no payment method signs Muse Code in. */
const MUSE_PAYMENT_REQUIRED = /requires a payment method/i;

/**
 * Why Meta turned down a Muse Code sign-in, in short, when it was for an
 * account with no payment method: `muse login` signs in, then Meta logs it
 * out again ("Muse Code requires a payment method — subscribe at …, then log
 * in again"). Names the page it linked to. Null when it said no such thing.
 */
export function musePaymentRequired(lines: readonly string[]): string | null {
  const said = lines.find((line) => MUSE_PAYMENT_REQUIRED.test(line));
  if (said === undefined) return null;
  const page = linksIn([said]).find((link) => link.startsWith('https://'));
  return `Meta needs a payment method on this account for Muse Code.${page ? ` Add one at ${page}, then sign in again.` : ' Add one in your Meta account, then sign in again.'}`;
}
