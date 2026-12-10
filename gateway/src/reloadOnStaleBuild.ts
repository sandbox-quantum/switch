const RELOADED_AT = "switch:reloaded-for-stale-build";
const LOOP_GUARD_MS = 10_000;

/** Reload the page when a chunk of the build it loaded is gone, which is what
 * a deploy does to a tab left open: the new index.html names new chunks. Not
 * again within a few seconds of the last reload, so a chunk that is missing
 * from the current build shows its error rather than reloading forever. */
export function reloadOnStaleBuild(win: Window): void {
  win.addEventListener("vite:preloadError", () => {
    const last = Number(win.sessionStorage.getItem(RELOADED_AT) ?? 0);
    if (Date.now() - last < LOOP_GUARD_MS) return;
    win.sessionStorage.setItem(RELOADED_AT, String(Date.now()));
    win.location.reload();
  });
}
