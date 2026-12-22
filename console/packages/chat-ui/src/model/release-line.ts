/**
 * Which release line a controller version is on, as Switch reads it: a
 * release's `x.y.z` is stable, a development build's `x.y.z-<prerelease>`
 * is not. Null for no version, or one in neither shape (it couldn't be read).
 * The shared vectors in `properties/contracts` hold the server and this to
 * the same answers.
 */
export function releaseLine(version: string | null): 'stable' | 'prerelease' | null {
  if (version === null || !/^\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?$/.test(version))
    return null;
  return version.includes('-') ? 'prerelease' : 'stable';
}
