import { Reaction } from 'mobx';
import { useLayoutEffect, useReducer, useRef } from 'react';

/** How long a render that never commits keeps watching before it lets go. */
const UNCOMMITTED_RENDER_TTL_MS = 10_000;

interface Watch {
  reaction: Reaction | null;
  mounted: boolean;
  /** Something `read` observed changed before the component committed. */
  changedBeforeCommit: boolean;
}

/**
 * Read MobX state from a hook, and re-render when what `read` observed changes.
 *
 * The hook-level counterpart of `observer`, for hooks whose callers are not
 * all observer components. mobx-react-lite 4 had `useObserver` for this; 5
 * removed it.
 *
 * Like `observer`, each component keeps one reaction for as long as it is
 * mounted, and every render tracks `read` as it is then, so a prop it closes
 * over is followed and what it observes stays observed across re-renders.
 */
export function useObserved<T>(read: () => T): T {
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  const ref = useRef<Watch | null>(null);
  const watch = (ref.current ??= { reaction: null, mounted: false, changedBeforeCommit: false });

  if (!watch.reaction) {
    const reaction = new Reaction('useObserved', () => {
      if (watch.mounted) rerender();
      else watch.changedBeforeCommit = true;
    });
    watch.reaction = reaction;
    // A render React throws away never runs the effect below.
    setTimeout(() => {
      if (!watch.mounted && watch.reaction === reaction) {
        reaction.dispose();
        watch.reaction = null;
      }
    }, UNCOMMITTED_RENDER_TTL_MS);
  }

  let value!: T;
  let threw = false;
  let error: unknown;
  // A reaction logs what its tracked function throws and carries on, so take
  // the error out and throw it here, where an error boundary can catch it.
  watch.reaction.track(() => {
    try {
      value = read();
    } catch (caught) {
      threw = true;
      error = caught;
    }
  });
  if (threw) throw error;

  useLayoutEffect(() => {
    const watch = ref.current!;
    watch.mounted = true;
    // Strict mode unmounts and remounts once, and a slow first commit can
    // outlive the timer: either way there is nothing tracking until the
    // next render.
    if (!watch.reaction || watch.changedBeforeCommit) {
      watch.changedBeforeCommit = false;
      rerender();
    }
    return () => {
      watch.mounted = false;
      watch.reaction?.dispose();
      watch.reaction = null;
    };
  }, []);

  return value;
}
