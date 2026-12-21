/**
 * Reading a Zulip `zuliprc` in the browser, so the connect form can fill in an
 * email and key without the file itself going anywhere.
 *
 * A zuliprc is the INI file Zulip offers on a bot's card, and for a person's
 * own account under Personal settings, Account & privacy:
 *
 * ```ini
 * [api]
 * email=switch-bot@zulip.example.com
 * key=<the bot's API key>
 * site=https://zulip.example.com
 * ```
 *
 * Only `[api]`'s `email`, `key` and `site` are read. The settings that change
 * how the connection is secured are refused rather than ignored, since Switch
 * would not honour them and the bot would then fail in a way the file does not
 * explain. Nothing here logs, keeps or repeats the text or the key: a refusal
 * names what is wrong, never the value.
 */

/** An account's credentials, as its zuliprc gives them. */
export type Zuliprc = {
  email: string;
  key: string;
  /** The organization's address, normalized; null when the file names none. */
  site: string | null;
};

export type ZuliprcRead = { kind: 'read'; zuliprc: Zuliprc } | { kind: 'refused'; reason: string };

/** Whose zuliprc is read, so a refusal names the right one: a bot's or a person's. */
export type ZuliprcOf = 'bot' | 'account';

/** What a refusal calls the account, and where its zuliprc comes from. */
const WHOSE: Record<ZuliprcOf, { who: string; from: string }> = {
  bot: { who: 'the bot', from: "the bot's card" },
  account: { who: 'the account', from: 'Account & privacy' },
};

export type ZulipAddress = { kind: 'address'; url: string } | { kind: 'refused'; reason: string };

/** Far more than any zuliprc, which is a few lines long. */
export const ZULIPRC_MAX_LENGTH = 64 * 1024;

/** How Zulip's own client could be told to treat the server's certificate, none of which Switch honours. */
const TLS_SETTINGS = ['insecure', 'cert_bundle', 'client_cert', 'client_cert_key'] as const;

const READ_SETTINGS = new Set(['email', 'key', 'site', ...TLS_SETTINGS]);

const HAS_SCHEME = /^[a-z][a-z0-9+.-]*:\/\//i;

const EXAMPLE_ADDRESS = 'https://zulip.example.com';

/**
 * `raw` as a Zulip organization's address: `https://` added where it has no
 * scheme, a trailing `/` or `/api` (which Zulip's own clients accept) taken
 * off, and anything else after the host refused. `what` starts each refusal,
 * so it says which address is wrong.
 */
export function zulipSiteUrl(raw: string, what: string): ZulipAddress {
  const trimmed = raw.trim();
  if (trimmed === '') return { kind: 'refused', reason: `${what} is empty.` };
  let url: URL;
  try {
    url = new URL(HAS_SCHEME.test(trimmed) ? trimmed : `https://${trimmed}`);
  } catch {
    return { kind: 'refused', reason: `${what} isn't a web address.` };
  }
  if (url.protocol !== 'https:' && url.protocol !== 'http:') {
    return { kind: 'refused', reason: `${what} must start with https://.` };
  }
  if (url.username !== '' || url.password !== '') {
    return { kind: 'refused', reason: `${what} must not carry a user name or password.` };
  }
  const path = url.pathname
    .replace(/\/+$/, '')
    .replace(/\/api$/, '')
    .replace(/\/+$/, '');
  if (path !== '' || url.search !== '' || url.hash !== '') {
    return {
      kind: 'refused',
      reason: `${what} must be the organization's address alone, like ${EXAMPLE_ADDRESS}, with nothing after it.`,
    };
  }
  return { kind: 'address', url: url.origin };
}

/**
 * The organization's address as a person types or pastes it. The address bar
 * of Zulip's web app ends in a view (`#narrow/…`, `#inbox`), which is dropped:
 * it is still the organization's address.
 */
export function zulipOrgAddress(raw: string): ZulipAddress {
  const hash = raw.indexOf('#');
  return zulipSiteUrl(hash === -1 ? raw : raw.slice(0, hash), 'That address');
}

/** Whether two normalized addresses name the same organization. */
export function sameZulipOrg(a: string, b: string): boolean {
  try {
    return new URL(a).origin === new URL(b).origin;
  } catch {
    return false;
  }
}

function refused(reason: string): ZuliprcRead {
  return { kind: 'refused', reason };
}

function listed(names: readonly string[]): string {
  if (names.length === 1) return names[0];
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}

/**
 * The email, key and site from a zuliprc's text, read the way Zulip's own
 * client reads the file (Python's `configparser`): `key=value` or
 * `key: value`, setting names in any case, `#` and `;` comment lines.
 */
export function readZuliprc(text: string, whose: ZuliprcOf): ZuliprcRead {
  const { who, from } = WHOSE[whose];
  if (text.length > ZULIPRC_MAX_LENGTH) {
    return refused(`This is too long to be a zuliprc, which is a few lines. Use ${who}'s own.`);
  }
  const settings = new Map<string, string>();
  let section: string | null = null;
  let sawApi = false;
  const lines = text.replace(/^\uFEFF/, '').split(/\r\n|\r|\n/);
  for (const [index, line] of lines.entries()) {
    const trimmed = line.trim();
    if (trimmed === '' || trimmed.startsWith('#') || trimmed.startsWith(';')) continue;
    const header = /^\[(.*)\]$/.exec(trimmed);
    if (header) {
      section = header[1].trim();
      if (section === 'api') sawApi = true;
      continue;
    }
    const at = [trimmed.indexOf('='), trimmed.indexOf(':')].filter((i) => i > 0);
    if (section === null || at.length === 0) {
      return refused(
        `This doesn't read as a zuliprc: line ${index + 1} is not a setting under a [section].`
      );
    }
    if (section !== 'api') continue;
    const split = Math.min(...at);
    const name = trimmed.slice(0, split).trim().toLowerCase();
    if (!READ_SETTINGS.has(name)) continue;
    if (settings.has(name)) return refused(`This zuliprc gives ${name} twice.`);
    settings.set(name, trimmed.slice(split + 1).trim());
  }

  if (!sawApi) {
    return refused(`This isn't a zuliprc: it has no [api] section. Use the one from ${from}.`);
  }
  const tls = TLS_SETTINGS.filter((name) => settings.has(name));
  if (tls.length > 0) {
    return refused(
      `This zuliprc sets ${listed(tls)}, which Switch does not support: it always checks the server's certificate and sends none of its own. Use the zuliprc from ${from} as Zulip gives it.`
    );
  }
  const email = settings.get('email') ?? '';
  const key = settings.get('key') ?? '';
  if (email === '') return refused(`This zuliprc has no email for ${who}.`);
  if (!/^[^\s@]+@[^\s@]+$/.test(email)) {
    return refused("The email in this zuliprc isn't an email address.");
  }
  if (key === '') return refused(`This zuliprc has no key for ${who}.`);
  if (/\s/.test(key)) return refused('The key in this zuliprc has a space in it.');

  const rawSite = settings.get('site');
  if (rawSite === undefined || rawSite === '') {
    return { kind: 'read', zuliprc: { email, key, site: null } };
  }
  const site = zulipSiteUrl(rawSite, 'The site in this zuliprc');
  if (site.kind === 'refused') return refused(site.reason);
  return { kind: 'read', zuliprc: { email, key, site: site.url } };
}

/** What Zulip refuses in a name (`UserProfile.NAME_INVALID_CHARS`), and its longest. */
const NAME_REFUSED = new Set(['*', '`', '\\', '>', '"', '@']);
const NAME_LIMIT = 100;

function nameCharacterAllowed(character: string): boolean {
  if (/[\p{Cc}\p{Cs}]/u.test(character)) return false;
  const code = character.codePointAt(0) ?? 0;
  return !(code >= 0xfdd0 && code <= 0xfdef) && (code & 0xfffe) !== 0xfffe;
}

/**
 * Why Zulip would refuse `name` for the bot Switch makes, whatever else the
 * organization holds, in the server's words; null where it takes it. The
 * server checks again, and Zulip says whether another account holds the name.
 */
export function zulipBotNameRefusal(name: string): string | null {
  const named = name.trim();
  if (named === '') return "Give the bot a name: it's the name people tag to reach your agents.";
  const characters = Array.from(named);
  if (characters.length > NAME_LIMIT) {
    return `The bot's name can be at most ${NAME_LIMIT} characters.`;
  }
  const refused = [...new Set(characters.filter((c) => NAME_REFUSED.has(c)))].sort();
  if (refused.length > 0) return `Zulip doesn't allow ${refused.join(' ')} in a name.`;
  if (!characters.every(nameCharacterAllowed)) {
    return "The bot's name has a character Zulip doesn't allow in a name.";
  }
  if (/\|\p{Nd}+$/u.test(named)) return "Zulip doesn't allow a name that ends in | and a number.";
  return null;
}
