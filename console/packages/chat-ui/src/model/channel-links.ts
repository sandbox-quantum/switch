/**
 * Translating a bridge's channel link into the forms that open it outside Switch.
 *
 * Each bridge hands out whichever link its platform prefers: an https URL
 * (Discord, Teams, Telegram, Zulip) or a private scheme only the desktop app answers
 * (Slack, Mattermost). Neither form does the whole job on its own:
 *
 * - the private scheme reaches nobody on a machine without the app, so
 *   {@link browserUrlForChannelLink} gives the web address for the same
 *   channel, the one form that opens anywhere;
 * - the desktop apps do not pick up their web links, so the web address lands
 *   in the browser even with the app installed, and
 *   {@link appUrlForChannelLink} gives the link the app itself answers.
 *
 * Console knows which apps are installed and picks one; a web page cannot, so
 * {@link webPageChannelLinks} offers the app's link with the web one beside it,
 * except for Teams, whose own web link already opens the app where there is one.
 */

/** Slack's web client, where a workspace/channel pair addresses a channel. */
const SLACK_WEB_CLIENT = 'https://app.slack.com/client';

/**
 * Hosts served over plain http. A deeplink carries a host but no scheme, so the
 * scheme has to be inferred: loopback is a local stack, anything else is a real
 * deployment on https.
 */
const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]', '0.0.0.0']);

/**
 * The web address for a bridge channel or workspace link, or null when the link
 * is not one we know how to translate.
 */
export function browserUrlForChannelLink(link: string): string | null {
  if (/^https?:\/\//i.test(link)) return link;
  if (link.startsWith('mattermost://')) return mattermostWebUrl(link);
  if (link.startsWith('slack://')) return slackWebUrl(link);
  return null;
}

/**
 * `mattermost://<host>/<team>/channels/<name>` addresses the same path the web
 * app serves, so only the origin has to change.
 */
function mattermostWebUrl(deeplink: string): string | null {
  const parsed = parseDeeplink(deeplink);
  if (!parsed) return null;

  const origin = webOriginOf(parsed);
  if (!origin) return null;

  const path = parsed.pathname.replace(/^\/+/, '');
  return path ? `${origin}/${path}` : origin;
}

/**
 * `slack://channel?team=<workspace>&id=<channel>` names the workspace and
 * channel that Slack's web client addresses positionally. The workspace alone
 * still resolves — that is the shape of the bridge-level "open the workspace"
 * link — but a channel id without one does not.
 */
function slackWebUrl(deeplink: string): string | null {
  const parsed = parseDeeplink(deeplink);
  if (!parsed) return null;

  const team = parsed.searchParams.get('team');
  if (!team) return null;

  const channel = parsed.searchParams.get('id');
  return channel ? `${SLACK_WEB_CLIENT}/${team}/${channel}` : `${SLACK_WEB_CLIENT}/${team}`;
}

/** Discord's web client, whose `/channels/…` paths its desktop app also takes. */
const DISCORD_CHANNELS = /^https:\/\/(?:www\.)?discord\.com(\/channels\/[^?#]*)/i;

/** Slack's web client path for a workspace, optionally followed by a channel. */
const SLACK_WEB_CLIENT_PATH = /^https:\/\/app\.slack\.com\/client\/([^/?#]+)(?:\/([^/?#]+))?/i;

/** A Teams deep link, whose `/l/…` path and query the desktop app takes after `msteams:`. */
const TEAMS_DEEP_LINK = /^https:\/\/teams\.microsoft\.com(\/l\/[^#]*)/i;

/** A Telegram link: its path, and its query if any. */
const TELEGRAM_LINK = /^https:\/\/(?:t|telegram)\.me\/([^?#]*)(?:\?([^#]*))?/i;

/** A public Telegram username, as `t.me/<username>` carries it. */
const TELEGRAM_USERNAME = /^[a-z][a-z0-9_]{3,31}$/i;

/** `t.me/<name>` paths that are Telegram features rather than a chat. */
const TELEGRAM_RESERVED = new Set([
  'addemoji',
  'addlist',
  'addstickers',
  'addtheme',
  'boost',
  'confirmphone',
  'contact',
  'giftcode',
  'invoice',
  'joinchat',
  'login',
  'proxy',
  'setlanguage',
  'share',
  'socks',
]);

const DIGITS = /^\d+$/;

/** The URL scheme a messaging platform's desktop app registers. */
export type ChannelAppScheme = 'slack' | 'discord' | 'msteams' | 'tg' | 'mattermost';

/**
 * The link the platform's desktop app answers for a bridge channel or workspace
 * link, with the URL scheme that app registers, or null for a link no desktop
 * app has its own form of (or that we do not know).
 *
 * Accepts either form a link reaches us in: the bridge's own, or the web
 * address {@link browserUrlForChannelLink} made from it (except Mattermost's,
 * which carries nothing that marks it as Mattermost). Only the app answers
 * these schemes.
 */
export function appUrlForChannelLink(
  link: string
): { scheme: ChannelAppScheme; url: string } | null {
  if (link.startsWith('slack://')) return { scheme: 'slack', url: link };
  if (link.startsWith('mattermost://')) return { scheme: 'mattermost', url: link };

  const slack = SLACK_WEB_CLIENT_PATH.exec(link);
  if (slack) {
    const [, team, channel] = slack;
    return {
      scheme: 'slack',
      url: channel ? `slack://channel?team=${team}&id=${channel}` : `slack://open?team=${team}`,
    };
  }

  const discord = DISCORD_CHANNELS.exec(link);
  // `discord://-/` is the authority Discord's own "open in app" links use.
  if (discord) return { scheme: 'discord', url: `discord://-${discord[1]}` };

  const teams = TEAMS_DEEP_LINK.exec(link);
  if (teams) return { scheme: 'msteams', url: `msteams:${teams[1]}` };

  const telegram = TELEGRAM_LINK.exec(link);
  if (telegram) {
    const url = telegramAppUrl(telegram[1], telegram[2] ?? '');
    if (url) return { scheme: 'tg', url };
  }

  return null;
}

/**
 * `t.me/<username>[/<post>]` resolves a public chat, keeping its query (a
 * bot's `start` payload); `t.me/c/<id>/<post>` is a post in a private
 * supergroup, which only its members can open.
 */
function telegramAppUrl(path: string, query: string): string | null {
  const segments = path.split('/').filter(Boolean);

  if (segments[0] === 'c') {
    const [, channel, post] = segments;
    if (segments.length !== 3 || !DIGITS.test(channel) || !DIGITS.test(post)) return null;
    return `tg://privatepost?channel=${channel}&post=${post}`;
  }

  const [username, post] = segments;
  if (segments.length < 1 || segments.length > 2) return null;
  if (!TELEGRAM_USERNAME.test(username) || TELEGRAM_RESERVED.has(username.toLowerCase())) {
    return null;
  }
  if (post !== undefined && !DIGITS.test(post)) return null;

  const params = [`domain=${username}`];
  if (post !== undefined) params.push(`post=${post}`);
  if (query) params.push(query);
  return `tg://resolve?${params.join('&')}`;
}

/**
 * The links a web page offers for a channel: `primary` for its button, and
 * `browser` for a smaller "open in the browser" link beside it.
 *
 * A web page cannot tell whether a desktop app is installed — a custom-scheme
 * link that nothing answers fails without a trace — so where the platform's app
 * has its own link the button opens the app and the web address stays one
 * click away. `browser` is null when `primary` already is the web address.
 *
 * Teams is the exception: its https link goes through Teams' own launch page,
 * which opens the desktop app where there is one and offers Teams on the web
 * where there is not, so it is the button and nothing goes beside it.
 */
export function webPageChannelLinks(link: string): { primary: string; browser: string | null } {
  const app = appUrlForChannelLink(link);
  const browser = browserUrlForChannelLink(link);
  if (app && app.scheme !== 'msteams') return { primary: app.url, browser };
  return { primary: browser ?? link, browser: null };
}

function parseDeeplink(deeplink: string): URL | null {
  try {
    // `new URL` on a custom scheme parses the authority as the host, leaving
    // the path and query after it verbatim.
    return new URL(deeplink);
  } catch {
    return null;
  }
}

function webOriginOf(parsed: URL): string | null {
  if (!parsed.host) return null;
  const scheme = LOOPBACK_HOSTS.has(parsed.hostname) ? 'http' : 'https';
  return `${scheme}://${parsed.host}`;
}
