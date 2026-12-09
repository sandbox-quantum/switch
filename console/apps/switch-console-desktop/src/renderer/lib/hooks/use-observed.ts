import { Reaction, reaction } from 'mobx';
import { useLayoutEffect, useReducer } from 'react';

/** How long a render that never commits keeps watching before it lets go. */
const UNCOMMITTED_RENDER_TTL_MS = 10_000;

/**
 * Read MobX state from a hook, and re-render when what `read` observed changes.
 *
 * The hook-level counterpart of `observer`, for hooks whose callers are not
 * all observer components. mobx-react-lite 4 had `useObserver` for this; 5
 * removed it.
 *
 * The render tracks what `read` touches, so a change made before the commit
 * (by a child's layout effect, say) still re-renders. After the commit a
 * reaction tracks `read` as it is now, including any prop it closes over.
 */
export function useObserved<T>(read: () => T): T {
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  const seen = { changed: false };
  const watch = new Reaction('useObserved', () => {
    seen.changed = true;
  });
  let value!: T;
  watch.track(() => {
    value = read();
  });
  // A render React throws away never runs the effect below.
  const expiry = setTimeout(() => watch.dispose(), UNCOMMITTED_RENDER_TTL_MS);
  useLayoutEffect(() => {
    clearTimeout(expiry);
    watch.dispose();
    const stop = reaction(read, () => rerender());
    if (seen.changed) rerender();
    return stop;
  });
  return value;
}
