import { SecretRequestCard } from '@switch-console/chat-ui/components/secret-request-card';
import type { AgentSecretRequest } from '@switch-console/chat-ui/contracts/agent-secrets';
import type { AnswerSecretRequestProps } from '@switch-console/chat-ui/host';
import { observer } from 'mobx-react-lite';
import { useEffect, useState } from 'react';
import type { ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import { useSecretAnswers } from './agent-secrets-tab';
import { seenSecretRequest } from './seen-secret-requests';
import { secretRequestsOwner, useAgentSecretRequests } from './use-agent-secret-requests';
import { useManagedAgents } from './use-managed-agents';

/**
 * A secret request from one of the viewer's agents in a chat, as Console
 * draws it: the form while it waits for them, how it ended once it does not.
 * It reads the same requests the Secrets section does.
 */
export const ChatSecretRequest = observer(function ChatSecretRequest(
  props: AnswerSecretRequestProps
) {
  const { serverId, requestId, askedAt, asker, answer, expiresAt } = props;
  const owner = secretRequestsOwner(serverId);
  const requests = useAgentSecretRequests(serverId, false);
  const listed = requests.data?.find((request) => request.request_id === requestId);
  // A request asked after the list was read is not in it yet: read it again, once.
  const behind =
    requests.isSuccess && listed === undefined && requests.dataUpdatedAt < Date.parse(askedAt);
  const { refetch } = requests;
  useEffect(() => {
    if (behind) void refetch();
  }, [behind, refetch]);
  // Kept once seen, so the card that answered it stays to say how, and whether the agent
  // was told; only for the person and workspace that listed it, and only this request.
  const [seen, setSeen] = useState<{
    owner: string | null;
    requestId: string;
    request: AgentSecretRequest;
  } | null>(null);
  useEffect(() => {
    if (listed) setSeen({ owner, requestId, request: listed });
  }, [listed, owner, requestId]);

  const request =
    listed ?? (seen?.owner === owner && seen.requestId === requestId ? seen.request : null);
  if (request)
    return <WaitingSecretRequest {...props} request={request} waiting={listed !== undefined} />;
  const settled = answer !== null || (requests.isSuccess && !behind && requests.data !== null);
  return (
    <SecretRequestCard
      asker={asker}
      answer={answer}
      expiresAt={expiresAt}
      state={
        settled
          ? { kind: 'settled', asked: seenSecretRequest(owner, requestId) }
          : { kind: 'notice' }
      }
    />
  );
});

function WaitingSecretRequest(
  props: AnswerSecretRequestProps & { request: AgentSecretRequest; waiting: boolean }
) {
  const agents = useManagedAgents(props.serverId);
  const agent = agents.data?.find((each) => each.agentId === props.request.agent_id);
  if (!agent)
    return (
      <SecretRequestCard
        asker={props.asker}
        answer={props.answer}
        expiresAt={props.expiresAt}
        state={props.waiting ? { kind: 'notice' } : { kind: 'settled', asked: props.request }}
      />
    );
  return <WaitingFor {...props} agent={agent} />;
}

function WaitingFor({
  agent,
  request,
  waiting,
  asker,
  answer,
  expiresAt,
}: AnswerSecretRequestProps & {
  agent: ManagedAgentView;
  request: AgentSecretRequest;
  /** Still in the owner's requests; once not, it was answered or lapsed. */
  waiting: boolean;
}) {
  const { sealing, give, decline } = useSecretAnswers(agent);
  return (
    <SecretRequestCard
      asker={asker}
      answer={answer}
      expiresAt={expiresAt}
      state={
        waiting || answer !== null
          ? { kind: 'waiting', request, sealing, give, decline }
          : { kind: 'settled', asked: request }
      }
    />
  );
}
