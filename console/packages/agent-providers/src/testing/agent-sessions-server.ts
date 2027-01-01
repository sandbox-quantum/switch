import { vi } from 'vitest';
import { changed } from './until';

type Fetch = (url: string, options: RequestInit) => Promise<Response>;

/** What a host sent to the `/agent-sessions` routes, in order. */
export type AgentSessionsCall = { method: string; path: string; body: unknown };

/**
 * Stubs `fetch` with `server`, answering the `/agent-sessions` routes itself:
 * activity and approval writes are accepted, and `outcomes` (settable per
 * test) is what `GET /agent-sessions/approvals/outcomes` returns. `server`
 * never sees those calls, so a test counting its own requests is unaffected.
 * Setting `state.unavailable` answers every such call with 503, as an
 * unreachable Switch would, and `state.refusesUsage` refuses an activity row
 * carrying usage with 422, as a server that predates it does, and
 * `state.refusesDelivery` one saying how a message sent mid-turn was delivered,
 * and `state.refusesStatusLine` one carrying a step's description, or a turn's
 * token count or background work, and `state.refusesTool` one carrying the
 * name of the tool a call invoked, and `state.refusesCancelled` does the same
 * for a turn row that says `cancelled`.
 * `state.startUnknown` answers a session start report with a bare 404, as a
 * server that predates that route does, and `state.startRefused` refuses one
 * with 422.
 */
export function stubSwitchFetch(server: Fetch, outcomes: unknown[] = []) {
  const calls: AgentSessionsCall[] = [];
  const state = {
    outcomes,
    unavailable: false,
    failNextActivity: false,
    refusesUsage: false,
    refusesSubagent: false,
    refusesDelivery: false,
    refusesCancelled: false,
    refusesStatusLine: false,
    refusesTool: false,
    refusesTargetRoom: false,
    startUnknown: false,
    startRefused: false,
  };
  vi.stubGlobal('fetch', async (url: string, options: RequestInit = {}) => {
    const path = new URL(url).pathname;
    if (!path.includes('/agent-sessions/')) return server(url, options);
    const method = options.method ?? 'GET';
    calls.push({
      method,
      path,
      body: typeof options.body === 'string' ? JSON.parse(options.body) : null,
    });
    changed();
    if (state.unavailable) return new Response('unavailable', { status: 503 });
    if (path.endsWith('/approvals/outcomes')) {
      const listed = state.outcomes;
      return Response.json(listed);
    }
    if (path.endsWith('/started')) {
      if (state.startUnknown) return Response.json({ detail: 'Not Found' }, { status: 404 });
      if (state.startRefused)
        return Response.json({ detail: [{ type: 'literal_error' }] }, { status: 422 });
      return Response.json({ reported: true });
    }
    if (path.endsWith('/activity')) {
      const body = calls.at(-1)!.body as Record<string, unknown>;
      if (state.failNextActivity && body.kind === 'tool-activity') {
        state.failNextActivity = false;
        return new Response('unavailable', { status: 503 });
      }
      if (state.refusesSubagent && 'subagent' in body)
        return Response.json({ detail: [{ type: 'extra_forbidden' }] }, { status: 422 });
      if (state.refusesDelivery && 'delivery' in body)
        return Response.json({ detail: [{ type: 'extra_forbidden' }] }, { status: 422 });
      if (
        state.refusesStatusLine &&
        ['description', 'output_tokens', 'background'].some((key) => key in body)
      )
        return Response.json({ detail: [{ type: 'extra_forbidden' }] }, { status: 422 });
      if (state.refusesTool && 'tool' in body)
        return Response.json({ detail: [{ type: 'extra_forbidden' }] }, { status: 422 });
      if (state.refusesTargetRoom && 'target_room_id' in body)
        return Response.json(
          { detail: [{ type: 'extra_forbidden', loc: ['body', 'target_room_id'] }] },
          { status: 422 }
        );
      if (typeof body.target_room_id === 'string' && body.target_room_id.length > 200)
        return Response.json(
          { detail: [{ type: 'string_too_long', loc: ['body', 'target_room_id'] }] },
          { status: 422 }
        );
      if (state.refusesUsage && 'usage' in body)
        return Response.json({ detail: [{ type: 'extra_forbidden' }] }, { status: 422 });
      if (state.refusesCancelled && body.status === 'cancelled')
        return Response.json({ detail: [{ type: 'literal_error' }] }, { status: 422 });
      return Response.json({ recorded: true });
    }
    return Response.json({});
  });
  return { calls, state };
}
