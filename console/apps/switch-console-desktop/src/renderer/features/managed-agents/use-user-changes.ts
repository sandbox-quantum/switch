import { type QueryClient, useQueryClient } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { events, rpc } from '@renderer/lib/ipc';
import { userChangesChannel } from '@shared/events/userChangesEvents';
import { MANAGED_AGENTS_KEY } from './use-managed-agents-key';

/**
 * One listener per server and workspace in this window, however many
 * components ask: every agent row reads the machines list through
 * `useRunsOnThisComputer`, and a listener per row turned one notice into a
 * read of the same lists per row. Each hook only follows whether the socket
 * is live.
 */
type Feed = {
  watchers: number;
  live: boolean;
  /** What the server sends notices for while live, as it said when it opened. */
  kinds: string[];
  onLive: Set<(live: boolean) => void>;
  stop: () => void;
};

const feeds = new Map<string, Feed>();

function startFeed(queryClient: QueryClient, serverId: string, workspaceId: string | null): Feed {
  const feed: Feed = { watchers: 0, live: false, kinds: [], onLive: new Set(), stop: () => {} };
  const setLive = (live: boolean) => {
    if (!live) feed.kinds = [];
    if (feed.live === live) return;
    feed.live = live;
    for (const notify of feed.onLive) notify(live);
  };
  const refresh = () =>
    void queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY, serverId] });
  let stopped = false;
  const off = events.on(userChangesChannel, (event) => {
    if (event.serverId !== serverId || event.workspaceId !== workspaceId) return;
    if (event.type === 'live') {
      feed.kinds = event.kinds;
      setLive(true);
      refresh();
    } else if (event.type === 'down') {
      setLive(false);
    } else {
      refresh();
    }
  });
  void rpc.userChanges.watch(serverId, workspaceId).then((kinds) => {
    if (stopped || kinds === null) return;
    feed.kinds = kinds;
    setLive(true);
    // Live from here on, the lists are polled only rarely: read them once now, as
    // the `live` notice does, so one read before the feed was up does not stay.
    refresh();
  });
  feed.stop = () => {
    stopped = true;
    off();
    setLive(false);
    void rpc.userChanges.unwatch(serverId, workspaceId);
  };
  return feed;
}

/**
 * Whether the server is pushing notices of `kind` for this workspace right
 * now, through a socket something in this window keeps open. False when
 * nothing watches it, so a caller that is told false keeps polling.
 */
export function pushesChanges(serverId: string, workspaceId: string | null, kind: string): boolean {
  const feed = feeds.get(feedKey(serverId, workspaceId));
  return feed !== undefined && feed.live && feed.kinds.includes(kind);
}

const feedKey = (serverId: string, workspaceId: string | null) =>
  `${serverId}\u0000${workspaceId ?? ''}`;

/**
 * Keep the change socket for this server and its workspace in scope open
 * while the component is shown (a session is one workspace's, so switching
 * workspace opens another), and
 * read the managed-agents lists again whenever the server says one changed.
 *
 * Returns whether the server is pushing changes right now. While it is not
 * (an older server, or the socket is between connections), callers keep
 * polling; when it opens, everything is read once, so a change missed while
 * it was closed shows up.
 */
export function useUserChangesLive(serverId: string | null): boolean {
  const queryClient = useQueryClient();
  const [live, setLive] = useState(false);
  const workspaceId = workspacesStore.idOnServerInScope(serverId);
  useEffect(() => {
    if (serverId === null) return;
    const key = feedKey(serverId, workspaceId);
    let feed = feeds.get(key);
    if (!feed) {
      feed = startFeed(queryClient, serverId, workspaceId);
      feeds.set(key, feed);
    }
    feed.watchers += 1;
    feed.onLive.add(setLive);
    setLive(feed.live);
    const held = feed;
    return () => {
      held.onLive.delete(setLive);
      setLive(false);
      held.watchers -= 1;
      if (held.watchers === 0) {
        feeds.delete(key);
        held.stop();
      }
    };
  }, [queryClient, serverId, workspaceId]);
  return live;
}
