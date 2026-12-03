import {
  appUrlForChannelLink,
  browserUrlForChannelLink,
} from '@switch-console/chat-ui/model/channel-links';
import { app } from 'electron';
import { appService } from '@main/core/app/service';
import { log } from '@main/lib/logger';

/**
 * Open a room's bridged channel, or a bridge's workspace, outside Switch Console.
 *
 * A channel opens in its platform's desktop app when it is installed (see
 * {@link appUrlForChannelLink}): the apps do not pick up their web links, so the
 * web address alone always lands in the browser. Without the app, and for a
 * platform with no app link, open the web address for the same channel — see
 * {@link browserUrlForChannelLink}. Handing the app-only
 * link to a machine without the app is what once made this do nothing at all,
 * so the app's link is used only when the system names an app for its scheme.
 *
 * Lives in the main process because which apps are installed is only known here.
 *
 * Throws when the channel cannot be opened, so the caller can say so. A link
 * that opens nothing is the failure this exists to stop repeating.
 */
export async function openRoomChannel(channelUrl: string): Promise<void> {
  const appLink = appUrlForChannelLink(channelUrl);
  if (appLink && hasAppFor(appLink.scheme)) {
    await appService.openExternal(appLink.url);
    return;
  }

  const target = browserUrlForChannelLink(channelUrl);
  if (!target) {
    throw new Error(`No web address is known for this channel link: ${channelUrl}`);
  }

  await appService.openExternal(target);
}

/** Whether the system has an app registered for `scheme://` links. */
function hasAppFor(scheme: string): boolean {
  try {
    return app.getApplicationNameForProtocol(`${scheme}://`).trim() !== '';
  } catch (error) {
    log.warn(`Could not tell whether an app handles ${scheme}:// links`, error);
    return false;
  }
}
