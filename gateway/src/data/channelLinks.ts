import { webPageChannelLinks } from "@switch-console/chat-ui/model/channel-links";

/**
 * Attributes for a link to `href`: a web page opens in a new tab, while a
 * desktop app's own link stays in this one, which the app takes without
 * leaving the page (a new tab would be left behind empty).
 */
export function linkTargetFor(href: string): { href: string; target?: "_blank"; rel?: string } {
  return /^https?:\/\//i.test(href) ? { href, target: "_blank", rel: "noopener noreferrer" } : { href };
}

/**
 * Open a channel or workspace link from a click: in the platform's desktop app
 * where it has its own link (see {@link webPageChannelLinks}), otherwise on the
 * web in a new tab.
 */
export function openChannelLink(link: string): void {
  const { href, target } = linkTargetFor(webPageChannelLinks(link).primary);
  if (target) window.open(href, target, "noopener,noreferrer");
  else window.location.assign(href);
}
