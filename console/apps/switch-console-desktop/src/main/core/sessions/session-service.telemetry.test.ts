import { describe, expect, it, vi, beforeEach } from 'vitest';

/**
 * What a session start reports when it does not happen.
 *
 * The success is reported from the `session:created` hook, which only fires on
 * one — so a start that fails has no bus to be heard on and is reported at the
 * service instead. These cover that the two describe the same thing in the same
 * terms, since the whole point is to compare them.
 */

const { hoisted } = vi.hoisted(() => ({
  hoisted: {
    createSession: vi.fn(),
    getAgentById: vi.fn(),
    getLocationById: vi.fn(),
    trackEvent: vi.fn(),
    getSession: vi.fn(),
    sessionRows: vi.fn(),
    mapSessionRow: vi.fn(),
    getLocation: vi.fn(),
    build: vi.fn(),
    register: vi.fn(),
  },
}));

vi.mock('./operations/createSession', () => ({ createSession: hoisted.createSession }));
vi.mock('@main/core/agents/getAgentById', () => ({ getAgentById: hoisted.getAgentById }));
vi.mock('@main/core/locations/store', () => ({ getLocationById: hoisted.getLocationById }));
vi.mock('@main/core/telemetry/telemetry-service', () => ({ trackEvent: hoisted.trackEvent }));
vi.mock('@main/core/switch-servers/server-kind', () => ({
  serverKindById: vi.fn(async (id: string | null) => (id === null ? 'unknown' : 'external')),
}));

// Provisioning reads the session row through the query builder before it can
// get as far as anything else, so the chain has to be walkable — otherwise the
// failure under test is the double, not the code.
vi.mock('@main/db/client', () => ({
  db: {
    update: () => ({ set: () => ({ where: async () => undefined }) }),
    select: () => ({ from: () => ({ where: () => ({ limit: () => hoisted.sessionRows() }) }) }),
  },
}));
vi.mock('@main/db/schema', () => ({ sessions: {} }));
vi.mock('@main/lib/events', () => ({ events: { emit: vi.fn() } }));
vi.mock('@main/lib/logger', () => ({
  log: { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() },
}));
vi.mock('@main/core/locations/location-manager', () => ({
  locationManager: { getLocation: hoisted.getLocation },
}));
vi.mock('./session-builder', () => ({ provisionSessionRuntime: hoisted.build }));
vi.mock('./session-runtime-manager', () => ({
  sessionRuntimeManager: { registerSession: hoisted.register, getAgent: vi.fn() },
}));
vi.mock('./utils/utils', () => ({ mapSessionRowToSession: hoisted.mapSessionRow }));
vi.mock('./operations/archiveSession', () => ({ archiveSession: vi.fn() }));
vi.mock('./operations/deleteSession', () => ({ deleteSession: vi.fn() }));
vi.mock('./operations/getSessions', () => ({ getSessions: vi.fn() }));
vi.mock('./operations/getSession', () => ({ getSession: hoisted.getSession }));
vi.mock('./operations/renameSession', () => ({ renameSession: vi.fn() }));
vi.mock('./operations/restoreSession', () => ({ restoreSession: vi.fn() }));
vi.mock('./operations/setSessionPinned', () => ({ setSessionPinned: vi.fn() }));
vi.mock('./operations/updateSessionStatus', () => ({ updateSessionStatus: vi.fn() }));

const { sessionService } = await import('./session-service');

const PARAMS = {
  id: 's-1',
  agentId: 'agent-1',
  title: 'Session',
  entryPoint: 'sidebar',
} as const;

/**
 * Let the deferred report run.
 *
 * Reporting is deliberately not awaited by the operation — it does database
 * reads the caller must not wait on — so a test has to give it a turn.
 */
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

function failWith(type: string, extra: Record<string, unknown> = {}) {
  hoisted.createSession.mockResolvedValue({ success: false, error: { type, ...extra } });
}

beforeEach(() => {
  vi.clearAllMocks();
  hoisted.getAgentById.mockResolvedValue({ id: 'agent-1', providerId: 'codex', locationId: 'loc' });
  hoisted.getLocationById.mockResolvedValue({ id: 'loc', sshHost: null });
});

describe('a session start that fails', () => {
  it('reports the failure with the reason as a code', async () => {
    failWith('spawn-failed', { message: 'boom' });

    await sessionService.createSession({ ...PARAMS });

    await settle();

    expect(hoisted.trackEvent).toHaveBeenCalledWith(
      'session_started',
      expect.objectContaining({
        outcome: 'failure',
        failure_reason: 'spawn_failed',
        agent_type: 'codex',
        location: 'local',
        entry_point: 'sidebar',
      }),
      expect.anything()
    );
  });

  it('never puts the spawn error message in the payload', async () => {
    failWith('spawn-failed', { message: 'ENOENT /Users/someone/secret-project/bin/codex' });

    await sessionService.createSession({ ...PARAMS });

    await settle();

    expect(JSON.stringify(hoisted.trackEvent.mock.calls)).not.toContain('secret-project');
  });

  it('says unknown rather than guessing when the agent is what is missing', async () => {
    // `agent-not-found` is itself one of the failures, so there is nothing to
    // read the shape from — and a guess here would be indistinguishable from a
    // real answer.
    hoisted.getAgentById.mockResolvedValue(undefined);
    failWith('agent-not-found');

    await sessionService.createSession({ ...PARAMS });

    await settle();

    expect(hoisted.trackEvent).toHaveBeenCalledWith(
      'session_started',
      expect.objectContaining({
        agent_type: 'unknown',
        location: 'unknown',
        failure_reason: 'agent_not_found',
      }),
      expect.anything()
    );
  });

  it('records whether a room and a prompt were asked for, not what they were', async () => {
    failWith('already-exists');

    await sessionService.createSession({
      ...PARAMS,
      initialPrompt: 'connect to room alpha and audit the deploy',
      connectedToRoom: true,
    });

    await settle();

    const [, properties] = hoisted.trackEvent.mock.calls[0] as [string, Record<string, unknown>];
    expect(properties.has_initial_prompt).toBe(true);
    expect(properties.connected_to_room).toBe(true);
    expect(JSON.stringify(properties)).not.toContain('alpha');
  });

  it('says no room was asked for when the caller declared none', async () => {
    failWith('already-exists');

    await sessionService.createSession({ ...PARAMS });

    await settle();

    expect(hoisted.trackEvent).toHaveBeenCalledWith(
      'session_started',
      expect.objectContaining({ connected_to_room: false }),
      expect.anything()
    );
  });

  it('treats whitespace as no prompt, the same test the create path applies', async () => {
    failWith('already-exists');

    await sessionService.createSession({ ...PARAMS, initialPrompt: '   ' });

    await settle();

    expect(hoisted.trackEvent).toHaveBeenCalledWith(
      'session_started',
      expect.objectContaining({ has_initial_prompt: false }),
      expect.anything()
    );
  });

  it('reports nothing when the poll fails to adopt a session, which nobody started', async () => {
    // Nearly always the poll finding a session it already took on: counting
    // that as a failed start would count a race no person was part of.
    failWith('already-exists');

    await sessionService.createSession({ ...PARAMS, startSource: 'adopted' });

    await settle();

    expect(hoisted.trackEvent).not.toHaveBeenCalled();
  });

  it('reports nothing itself when the session starts', async () => {
    // The hook reports that one; reporting here as well would double-count it.
    hoisted.createSession.mockResolvedValue({
      success: true,
      data: { session: { id: 's-1', agentId: 'agent-1', providerId: 'codex' } },
    });

    await sessionService.createSession({ ...PARAMS });

    await settle();

    expect(hoisted.trackEvent).not.toHaveBeenCalled();
  });

  it('passes what the caller declared to the hook when the session does start', async () => {
    // The room flag only reaches a successful start this way, so asserting it
    // on a failure leaves the path every real session takes uncovered — and an
    // inverted flag looks the same from there.
    hoisted.createSession.mockResolvedValue({
      success: true,
      data: { session: { id: 's-1', agentId: 'agent-1', providerId: 'codex' } },
    });
    const created = vi.fn();
    const off = sessionService.on('session:created', created);

    await sessionService.createSession({ ...PARAMS, connectedToRoom: true });
    await settle();
    off();

    expect(created).toHaveBeenCalledWith(
      expect.objectContaining({ id: 's-1' }),
      expect.objectContaining({ connectedToRoom: true })
    );
  });
});

describe('provisioning a session again', () => {
  // Provisioning fails the way it does in the field: the session's row is
  // there, its agent's location is not open, and the service raises that
  // itself. Nothing here stands in for a step the service does not take.
  beforeEach(() => {
    hoisted.getSession.mockResolvedValue({
      id: 's-1',
      agentId: 'agent-1',
      providerId: 'codex',
      agentLocationId: 'loc',
    });
    hoisted.sessionRows.mockResolvedValue([{ id: 's-1', agentId: 'agent-1' }]);
    hoisted.mapSessionRow.mockReturnValue({
      id: 's-1',
      agentId: 'agent-1',
      providerId: 'codex',
      agentName: 'agent one',
    });
    hoisted.getLocation.mockReturnValue(undefined);
  });

  it('says nothing for a first attempt, which is not a retry', async () => {
    // Nearly every session is provisioned once. Counting those would bury the
    // thing worth knowing, which is whether a second attempt worked.
    await sessionService.provisionSession('s-1');
    await settle();

    expect(hoisted.trackEvent).not.toHaveBeenCalled();
  });

  it('separates a retry someone asked for from one the app made on its own', async () => {
    // Activity is counted per event name, so the app reopening a session by
    // itself needs a name of its own; a click on the session stays a person's.
    await sessionService.provisionSession('s-1', 'retry_button');
    await settle();
    await sessionService.provisionSession('s-1', 'session_click');
    await settle();
    await sessionService.provisionSession('s-1', 'auto');
    await settle();

    expect(hoisted.trackEvent.mock.calls).toEqual([
      [
        'session_provision_retried',
        { agent_type: 'codex', location: 'local', trigger: 'retry_button', outcome: 'failure' },
      ],
      [
        'session_provision_retried',
        { agent_type: 'codex', location: 'local', trigger: 'session_click', outcome: 'failure' },
      ],
      ['session_reopened', { agent_type: 'codex', location: 'local', outcome: 'failure' }],
    ]);
  });

  it('reports a retry that failed rather than throwing it away', async () => {
    // The whole point: the failure used to be thrown, so nothing could report
    // it and the renderer's error branch was unreachable.
    await sessionService.provisionSession('s-1', 'retry_button');
    await settle();

    expect(hoisted.trackEvent).toHaveBeenCalledWith(
      'session_provision_retried',
      expect.objectContaining({ outcome: 'failure', agent_type: 'codex', location: 'local' })
    );
  });

  it('hands the failure back as a value the caller can act on', async () => {
    const result = await sessionService.provisionSession('s-1', 'retry_button');
    await settle();

    expect(result.success).toBe(false);
  });

  it('never puts the failure message in the payload', async () => {
    // The message names the agent, because the person reading it has to know
    // which one to reopen. The agent is theirs and so is its name: the error
    // handed back to them is the only place it belongs.
    hoisted.mapSessionRow.mockReturnValue({
      id: 's-1',
      agentId: 'agent-1',
      providerId: 'codex',
      agentName: 'secret-project bot',
    });

    const result = await sessionService.provisionSession('s-1', 'auto');

    await settle();

    expect(JSON.stringify(result)).toContain('secret-project');
    expect(hoisted.trackEvent).toHaveBeenCalled();
    expect(JSON.stringify(hoisted.trackEvent.mock.calls)).not.toContain('secret-project');
  });
});

describe('concurrent session provisioning', () => {
  beforeEach(() => {
    hoisted.sessionRows.mockResolvedValue([{ id: 's-1', agentId: 'agent-1' }]);
    hoisted.mapSessionRow.mockReturnValue({ id: 's-1', agentId: 'agent-1' });
    hoisted.getLocation.mockReturnValue({ locationId: 'loc', dir: '/workspace', ctx: {} });
    hoisted.register.mockResolvedValue(undefined);
  });

  it('builds and registers one runtime when two callers open the same session', async () => {
    const built = Promise.withResolvers<{ path: string; locationId: string }>();
    hoisted.build.mockReturnValueOnce(built.promise);
    const first = sessionService.provisionSession('s-1');
    const second = sessionService.provisionSession('s-1');
    await vi.waitFor(() => expect(hoisted.build).toHaveBeenCalledTimes(1));
    built.resolve({ path: '/workspace', locationId: 'loc' });
    expect(await first).toEqual(await second);
    expect(hoisted.register).toHaveBeenCalledTimes(1);
  });

  it('releases a failed attempt so the next explicit retry can provision', async () => {
    hoisted.build.mockRejectedValueOnce(new Error('Host unavailable'));
    expect((await sessionService.provisionSession('s-1')).success).toBe(false);
    hoisted.build.mockResolvedValueOnce({ path: '/workspace', locationId: 'loc' });
    expect((await sessionService.provisionSession('s-1')).success).toBe(true);
    expect(hoisted.build).toHaveBeenCalledTimes(2);
  });
});
