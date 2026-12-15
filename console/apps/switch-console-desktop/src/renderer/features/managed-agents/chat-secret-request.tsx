import { SecretRequestCard } from '@switch-console/chat-ui/components/secret-request-card';
import type { AgentSecretRequest } from '@switch-console/chat-ui/contracts/agent-secrets';
import type { AnswerSecretRequestProps } from '@switch-console/chat-ui/host';
import { useEffect, useState } from 'react';
import type { ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import { useAgentSecretRequests, useSecretAnswers } from './agent-secrets-tab';
import { useManagedAgents } from './use-managed-agents';

/**
 * An agent's secret request in a chat, as Console draws it: the owner's form
 * while it waits for them, how it ended once it does not, and the notice alone
 * for anyone else. It reads the same requests the Secrets section does.
 */
export function ChatSecretRequest(props: AnswerSecretRequestProps) {
  const { serverId, requestId, askedAt, agentId, outcome, expiresAt, notice } = props;
  const requests = useAgentSecretRequests(serverId, false);
  const listed = requests.data?.find((request) => request.request_id === requestId);
  // A request asked after the list was read is not in it yet: read it again, once.
  const behind =
    requests.isSuccess && listed === undefined && requests.dataUpdatedAt < Date.parse(askedAt);
  const { refetch } = requests;
  useEffect(() => {
    if (behind) void refetch();
  }, [behind, refetch]);

  // Kept once seen, so the card that answered it stays to say how, and whether the agent was told.
  const [seen, setSeen] = useState<AgentSecretRequest | null>(null);
  useEffect(() => {
    if (listed) setSeen(listed);
  }, [listed]);
  const request = listed ?? seen;
  if (request)
    return <WaitingSecretRequest {...props} request={request} waiting={listed !== undefined} />;
  // The chat checked the viewer owns the agent; an older notice names none, so only a listed request is theirs.
  const settled = agentId !== null && (outcome !== null || (requests.isSuccess && !behind));
  return (
    <SecretRequestCard
      notice={notice}
      outcome={outcome}
      expiresAt={expiresAt}
      state={settled && requests.data !== null ? { kind: 'settled' } : { kind: 'notice' }}
    />
  );
}

function WaitingSecretRequest({
  serverId,
  request,
  waiting,
  notice,
  outcome,
  expiresAt,
}: AnswerSecretRequestProps & { request: AgentSecretRequest; waiting: boolean }) {
  const agents = useManagedAgents(serverId);
  const agent = agents.data?.find((each) => each.agentId === request.agent_id);
  if (!agent)
    return (
      <SecretRequestCard
        notice={notice}
        outcome={outcome}
        expiresAt={expiresAt}
        state={{ kind: waiting ? 'notice' : 'settled' }}
      />
    );
  return (
    <WaitingFor
      agent={agent}
      request={request}
      waiting={waiting}
      notice={notice}
      outcome={outcome}
      expiresAt={expiresAt}
    />
  );
}

function WaitingFor({
  agent,
  request,
  waiting,
  notice,
  outcome,
  expiresAt,
}: Pick<AnswerSecretRequestProps, 'notice' | 'outcome' | 'expiresAt'> & {
  agent: ManagedAgentView;
  request: AgentSecretRequest;
  /** Still in the owner's requests; once not, it was answered or lapsed. */
  waiting: boolean;
}) {
  const { sealing, give, decline } = useSecretAnswers(agent);
  return (
    <SecretRequestCard
      notice={notice}
      outcome={outcome}
      expiresAt={expiresAt}
      state={waiting ? { kind: 'waiting', request, sealing, give, decline } : { kind: 'settled' }}
    />
  );
}
