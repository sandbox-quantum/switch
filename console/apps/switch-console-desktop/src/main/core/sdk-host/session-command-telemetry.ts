import {
  snapshotSchema,
  type ClientCommand,
  type CommandBody,
  type CommandStatus,
} from '@switch-console/shared/session-v1';
import { getAgentById } from '@main/core/agents/getAgentById';
import { serverKindById } from '@main/core/switch-servers/server-kind';
import { agentTypeOf } from '@main/core/telemetry/agent-type';
import type { TelemetryEventMap } from '@main/core/telemetry/events';
import { trackEvent } from '@main/core/telemetry/telemetry-service';
import { log } from '@main/lib/logger';
import { askHost, submitSessionCommand } from './session-commands';

/**
 * What a person does to a session from the session view, which goes to the
 * session's host and never past the Switch server: Stop, Reset, Compact and
 * Retry (`session_control`), and an answer to a permission request or question
 * (`approval_answered`). The server sees the same from a room or a chat and
 * reports those itself.
 *
 * Reported here, where the interface's command is sent, so nothing the
 * interface says can report something nobody did. Only the commands the
 * interface sends: the app's own (an initial prompt, a stop on removal) go
 * to `submitSessionCommand` directly and are not a person's doing. A command
 * sent again by reconciliation is the same command, and is not reported again.
 */

type Control = TelemetryEventMap['session_control']['action'];
type Decision = TelemetryEventMap['approval_answered']['decision'];
type Failure = TelemetryEventMap['session_control']['failure_reason'];

/** The control a command is, or null for one that is not. */
export function controlOf(body: CommandBody): Control | null {
  switch (body.type) {
    case 'turn.interrupt':
      return 'interrupt';
    case 'session.reset':
      return 'reset';
    case 'session.compact':
      return 'compact';
    case 'message.retry':
      return 'retry';
    default:
      return null;
  }
}

const DECISIONS: Record<string, Decision> = {
  accept: 'accept',
  acceptForSession: 'accept_for_session',
  decline: 'decline',
  cancel: 'cancel',
};

/** Send a command from the session view, and report it if it is one of these. */
export async function submitReportedSessionCommand(
  agentId: string,
  command: ClientCommand
): Promise<CommandStatus> {
  const control = controlOf(command.body);
  const answer = command.body.type === 'request.answer' ? command.body : null;
  if (control === null && answer === null) return submitSessionCommand(agentId, command);
  let status: CommandStatus;
  try {
    status = await submitSessionCommand(agentId, command);
  } catch (error) {
    report(agentId, command, 'error');
    throw error;
  }
  report(agentId, command, status.status === 'rejected' ? 'rejected' : 'none');
  return status;
}

/** Not awaited: the reads that describe the command are ours, not the person's. */
function report(agentId: string, command: ClientCommand, failure: Failure): void {
  void describe(agentId, command, failure).catch((error: unknown) => {
    log.warn('telemetry: could not report a session view command', {
      event: 'telemetry_session_command',
      error: String(error),
    });
  });
}

async function describe(agentId: string, command: ClientCommand, failure: Failure): Promise<void> {
  const agent = await getAgentById(agentId);
  const serverId = agent?.serverId ?? null;
  const shape = {
    agent_type: agent ? agentTypeOf(agent.providerId) : ('unknown' as const),
    server_kind: await serverKindById(serverId),
    outcome: failure === 'none' ? ('success' as const) : ('failure' as const),
    failure_reason: failure,
  };
  const control = controlOf(command.body);
  if (control !== null) {
    trackEvent('session_control', { action: control, ...shape }, { serverId });
    return;
  }
  if (command.body.type !== 'request.answer') return;
  const { answer, requestId } = command.body;
  trackEvent(
    'approval_answered',
    {
      kind: answer.kind,
      decision:
        answer.kind === 'questions'
          ? 'answered'
          : await decisionOf(agentId, command.sessionId, requestId, answer.optionId),
      ...shape,
    },
    { serverId }
  );
}

/**
 * Which kind of option `optionId` is on the request, read back from the host:
 * the command names only the option. `unknown` when it cannot be read.
 */
async function decisionOf(
  agentId: string,
  sessionId: string,
  requestId: string,
  optionId: string
): Promise<Decision> {
  try {
    const snapshot = snapshotSchema.parse(await askHost(agentId, sessionId, { type: 'snapshot' }));
    const request = snapshot.requests.find((each) => each.requestId === requestId);
    if (request?.content.kind !== 'approval') return 'unknown';
    const option = request.content.options.find((each) => each.optionId === optionId);
    return option ? (DECISIONS[option.decision] ?? 'unknown') : 'unknown';
  } catch (error) {
    log.warn('telemetry: could not read which option a request was answered with', {
      event: 'telemetry_session_command',
      error: String(error),
    });
    return 'unknown';
  }
}
