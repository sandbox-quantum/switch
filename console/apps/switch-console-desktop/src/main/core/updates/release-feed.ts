import { RELEASE_REPO_NAME, RELEASE_REPO_OWNER } from '@shared/app-identity';

const RELEASES_API_URL = `https://api.github.com/repos/${RELEASE_REPO_OWNER}/${RELEASE_REPO_NAME}/releases`;
const RELEASES_DOWNLOAD_URL = `https://github.com/${RELEASE_REPO_OWNER}/${RELEASE_REPO_NAME}/releases/download`;
const PAGE_SIZE = 100;
/**
 * How far back to look. The repo also publishes a prerelease for every agents
 * controller build, several a day, so a Switch Console release can sit a few
 * pages down.
 */
const MAX_PAGES = 5;

/** Stable tags as .github/workflows/switch-console-release.yml accepts them. */
const STABLE_TAG = /^switch-console-v\d+\.\d+\.\d+$/;
/** Canary tags as .github/workflows/switch-console-release.yml accepts them. */
const CANARY_TAG = /^v\d+\.\d+\.\d+-canary\.(\d+|rc\.\d+)$/;

interface GitHubRelease {
  tag_name: string;
  draft: boolean;
  prerelease: boolean;
}

function isChannelRelease(release: GitHubRelease, isCanary: boolean): boolean {
  if (release.draft) return false;
  if (isCanary) return CANARY_TAG.test(release.tag_name);
  return !release.prerelease && STABLE_TAG.test(release.tag_name);
}

/**
 * The tag of the newest published Switch Console release on this channel.
 *
 * The repo holds the releases of every Switch component: core (`switch-v*`),
 * the agents controller, and Switch Console. electron-updater's own GitHub
 * provider cannot tell them apart. For stable it reads the release GitHub marks
 * Latest, which a core release takes when it is published, and the check then
 * fails with a 404 on `latest-mac.yml`. For a prerelease it reads the releases
 * Atom feed, which lists only the ten newest releases, and the agents
 * controller's builds push every canary out of it within hours.
 *
 * The releases API pages further back, and GitHub lists releases newest first,
 * so the first match is the latest.
 */
export async function findLatestReleaseTag(isCanary: boolean): Promise<string> {
  const channel = isCanary ? 'canary' : 'stable';
  for (let page = 1; page <= MAX_PAGES; page++) {
    const response = await fetch(`${RELEASES_API_URL}?per_page=${PAGE_SIZE}&page=${page}`, {
      headers: { Accept: 'application/vnd.github+json', 'Cache-Control': 'no-cache' },
    });
    if (!response.ok) {
      throw new Error(
        `Could not list ${channel} releases: GitHub answered HTTP ${response.status}`
      );
    }
    const releases = (await response.json()) as GitHubRelease[];
    const match = releases.find((r) => isChannelRelease(r, isCanary));
    if (match) return match.tag_name;
    if (releases.length < PAGE_SIZE) break;
  }
  throw new Error(
    `No published ${channel} Switch Console release among the newest ${MAX_PAGES * PAGE_SIZE} releases of the repo`
  );
}

/**
 * The download URL of the newest published release on this channel, for
 * electron-updater's generic provider to read the channel file (`latest*.yml`
 * or `canary*.yml`) and the installers from.
 */
export async function resolveFeedUrl(isCanary: boolean): Promise<string> {
  return `${RELEASES_DOWNLOAD_URL}/${await findLatestReleaseTag(isCanary)}`;
}
