import type * as SessionV1 from '@switch-console/shared/session-v1';
import type { ClientCommand, CommandBody } from '@switch-console/shared/session-v1';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { askHost, getAgentById, serverKindById, submitSessionCommand, trackEvent } = vi.hoisted(
  () => ({
    askHost: vi.fn(),
    getAgentById: vi.fn(),
    serverKindById: vi.fn(),
    submitSessionCommand: vi.fn(),
    trackEvent: vi.fn(),
  })
);

vi.mock('./session-commands', () => ({ askHost, submitSessionCommand }));
vi.mock('@main/core/agents/getAgentById', () => ({ getAgentById }));
vi.mock('@main/core/switch-servers/server-kind', () => ({ serverKindById }));
vi.mock('@main/core/telemetry/telemetry-service', () => ({ trackEvent }));
vi.mock('@main/lib/logger', () => ({ log: { warn: vi.fn() } }));
vi.mock('@switch-console/shared/session-v1', async (original) => ({
  ...(await original<typeof SessionV1>()),
  // The host's snapshot is taken as it comes: the tests give only the part read.
  snapshotSchema: { parse: (value: unknown) => value },
}));

const { submitReportedSessionCommand } = await import('./session-command-telemetry');

function command(body: CommandBody): ClientCommand {
  return { contractVersion: 1, commandId: 'cmd-1', sessionId: 'ses-1', epoch: 'ep-1', body };
}

const APPLIED = { commandId: 'cmd-1', status: 'applied', code: null, message: null };

/** Reporting is not awaited by the command it describes. */
async function reported(): Promise<void> {
  await vi.waitFor(() => expect(trackEvent).toHaveBeenCalled());
}

beforeEach(() => {
  vi.clearAllMocks();
  getAgentById.mockResolvedValue({ id: 'agent-1', providerId: 'claude', serverId: 'srv-1' });
  serverKindById.mockResolvedValue('cloud');
  submitSessionCommand.mockResolvedValue(APPLIED);
});

describe('a control sent from the session view', () => {
  it.each([
    [{ type: 'turn.interrupt', turnId: 't-1' }, 'interrupt'],
    [{ type: 'session.reset' }, 'reset'],
    [{ type: 'session.compact' }, 'compact'],
    [{ type: 'message.retry', messageId: 'm-1' }, 'retry'],
  ] as const)('reports %o as %s, under the agent’s server', async (body, action) => {
    await submitReportedSessionCommand('agent-1', command(body));
    await reported();

    expect(trackEvent).toHaveBeenCalledWith(
      'session_control',
      {
        action,
        agent_type: 'claude',
        server_kind: 'cloud',
        outcome: 'success',
        failure_reason: 'none',
      },
      { serverId: 'srv-1' }
    );
  });

  it('says so when the host refused it, and when it could not be sent', async () => {
    submitSessionCommand.mockResolvedValueOnce({ ...APPLIED, status: 'rejected' });
    await submitReportedSessionCommand('agent-1', command({ type: 'session.reset' }));
    await reported();
    expect(trackEvent.mock.calls[0]![1]).toMatchObject({
      outcome: 'failure',
      failure_reason: 'rejected',
    });

    trackEvent.mockClear();
    submitSessionCommand.mockRejectedValueOnce(new Error('host gone'));
    await expect(
      submitReportedSessionCommand('agent-1', command({ type: 'session.reset' }))
    ).rejects.toThrow('host gone');
    await reported();
    expect(trackEvent.mock.calls[0]![1]).toMatchObject({
      outcome: 'failure',
      failure_reason: 'error',
    });
  });

  it('reports nothing for an ordinary message', async () => {
    await submitReportedSessionCommand(
      'agent-1',
      command({ type: 'message.send', text: 'hello', attachments: [], delivery: 'queue' })
    );
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(trackEvent).not.toHaveBeenCalled();
  });
});

describe('an answer given in the session view', () => {
  function snapshotWith(decision: string) {
    return {
      requests: [
        {
          requestId: 'req-1',
          content: {
            kind: 'approval',
            title: 'Run a command',
            detail: null,
            options: [{ optionId: 'opt-1', label: 'Allow', decision }],
          },
        },
      ],
    };
  }

  it.each([
    ['accept', 'accept'],
    ['acceptForSession', 'accept_for_session'],
    ['decline', 'decline'],
    ['cancel', 'cancel'],
  ])('reports an approval answered with a %s option as %s', async (decision, reportedAs) => {
    askHost.mockResolvedValue(snapshotWith(decision));
    await submitReportedSessionCommand(
      'agent-1',
      command({
        type: 'request.answer',
        requestId: 'req-1',
        expectedRevision: 1,
        answer: { kind: 'approval', optionId: 'opt-1' },
      })
    );
    await reported();

    expect(trackEvent).toHaveBeenCalledWith(
      'approval_answered',
      {
        kind: 'approval',
        decision: reportedAs,
        agent_type: 'claude',
        server_kind: 'cloud',
        outcome: 'success',
        failure_reason: 'none',
      },
      { serverId: 'srv-1' }
    );
    // Only which kind of option: never its label, the request's title or detail.
    expect(JSON.stringify(trackEvent.mock.calls)).not.toContain('Run a command');
    expect(JSON.stringify(trackEvent.mock.calls)).not.toContain('Allow');
  });

  it('reports questions as answered, without reading anything back', async () => {
    await submitReportedSessionCommand(
      'agent-1',
      command({
        type: 'request.answer',
        requestId: 'req-1',
        expectedRevision: 1,
        answer: {
          kind: 'questions',
          answers: [{ questionId: 'q-1', selectedOptionIds: [], customText: 'my secret plan' }],
        },
      })
    );
    await reported();

    expect(askHost).not.toHaveBeenCalled();
    expect(trackEvent.mock.calls[0]![1]).toMatchObject({ kind: 'questions', decision: 'answered' });
    expect(JSON.stringify(trackEvent.mock.calls)).not.toContain('my secret plan');
  });

  it('says unknown when the request cannot be read back', async () => {
    askHost.mockRejectedValue(new Error('host gone'));
    await submitReportedSessionCommand(
      'agent-1',
      command({
        type: 'request.answer',
        requestId: 'req-1',
        expectedRevision: 1,
        answer: { kind: 'approval', optionId: 'opt-1' },
      })
    );
    await reported();

    expect(trackEvent.mock.calls[0]![1]).toMatchObject({ decision: 'unknown' });
  });
});
