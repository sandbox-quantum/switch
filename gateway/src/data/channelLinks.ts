import {
  type ChannelAppScheme,
  webPageChannelLinks,
} from "@switch-console/chat-ui/model/channel-links";

const APP_SCHEMES: ReadonlySet<string> = new Set<ChannelAppScheme>([
  "slack",
  "discord",
  "msteams",
  "tg",
  "mattermost",
]);

function isAppLink(href: string): boolean {
  const scheme = /^([a-z]+):/i.exec(href)?.[1].toLowerCase();
  return scheme !== undefined && APP_SCHEMES.has(scheme);
}

/**
 * Attributes for a link to `href`: a web page opens in a new tab, while a
 * desktop app's own link stays in this one, which the app takes without
 * leaving the page (a new tab would be left behind empty).
 */
export function linkTargetFor(href: string): { href?: string; target?: "_blank"; rel?: string } {
  if (/^https?:\/\//i.test(href)) {
    return { href, target: "_blank", rel: "noopener noreferrer" };
  }
  if (isAppLink(href)) return { href };
  console.warn("Not linking to a channel link with an unrecognised scheme:", href.split(":", 1)[0]);
  return {};
}

/**
 * Open a channel or workspace link from a click: in the platform's desktop app
 * where it has its own link (see {@link webPageChannelLinks}), otherwise on the
 * web in a new tab.
 */
export function openChannelLink(link: string): void {
  const { href, target } = linkTargetFor(webPageChannelLinks(link).primary);
  if (!href) throw new Error("Switch was given a channel link it does not recognise, so it was not opened.");
  if (target) window.open(href, target, "noopener,noreferrer");
  else window.location.assign(href);
}
