import { log } from '@main/lib/logger';
import { SWITCH_CONSOLE_RELEASES_URL } from '@shared/urls';
import { findLatestReleaseTag } from './release-feed';

/**
 * The page to download this channel's newest release from by hand.
 *
 * Read from GitHub, never built from a version number. A version can name a
 * release that is not there: the dev harness makes its versions up, and the
 * release workflow deletes all but the newest canaries.
 *
 * Not `/releases/latest`: that is whichever release GitHub marks Latest, and a
 * core `switch-v*` release takes the mark when it is published.
 */
export async function manualDownloadUrl(isCanary: boolean): Promise<string> {
  try {
    return `${SWITCH_CONSOLE_RELEASES_URL}/tag/${await findLatestReleaseTag(isCanary)}`;
  } catch (error) {
    // The list of releases still has the release, among other components' builds.
    log.warn('Could not find the newest release; opening the releases list instead', {
      event: 'update.manual_download',
      stage: 'resolve',
      errorCode: 'release_lookup_failed',
      error: String(error),
    });
    return SWITCH_CONSOLE_RELEASES_URL;
  }
}
