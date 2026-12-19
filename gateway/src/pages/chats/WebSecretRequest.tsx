import type { ManagedAgentView } from "@switch-console/chat-ui/client/agents-client";
import { SecretRequestCard } from "@switch-console/chat-ui/components/secret-request-card";
import type { AgentSecretRequest } from "@switch-console/chat-ui/contracts/agent-secrets";
import type { AnswerSecretRequestProps } from "@switch-console/chat-ui/host";
import { useEffect, useState } from "react";
import { useManagedAgent } from "../../data/useManagedAgent";
import { useAgentSecretRequests, useSecretAnswers } from "./AgentSecretsView";

/**
 * A secret request from one of the viewer's agents in a chat, as Console
 * draws it: the form while it waits for them, how it ended once it does not.
 * It reads the same requests the Secrets section does, and gives and
 * declines as that section does.
 */
export function WebSecretRequest(props: AnswerSecretRequestProps) {
  const { requestId, askedAt, asker, answer, expiresAt } = props;
  const requests = useAgentSecretRequests(false);
  const listed = requests.data?.find((request) => request.request_id === requestId);
  // A request asked after the list was read is not in it yet: read it again, once.
  const behind = requests.isSuccess && listed === undefined && requests.dataUpdatedAt < Date.parse(askedAt);
  const { refetch } = requests;
  useEffect(() => {
    if (behind) void refetch();
  }, [behind, refetch]);
  // Kept once seen, so the card that answered it stays to say how, and whether the agent was told.
  const [seen, setSeen] = useState<AgentSecretRequest | null>(null);
  useEffect(() => {
    if (listed) setSeen(listed);
  }, [listed]);

  const request = listed ?? (seen?.request_id === requestId ? seen : null);
  if (request) return <WaitingSecretRequest {...props} request={request} waiting={listed !== undefined} />;
  // shortcut: Console remembers what each request asked for on the computer, so its card
  // still names an answered one after a reload; this one does not. Share Console's
  // seen-secret-requests store if people miss the name.
  const settled = answer !== null || (requests.isSuccess && !behind && requests.data !== null);
  return (
    <SecretRequestCard
      asker={asker}
      answer={answer}
      expiresAt={expiresAt}
      state={settled ? { kind: "settled", asked: null } : { kind: "notice" }}
    />
  );
}

function WaitingSecretRequest(props: AnswerSecretRequestProps & { request: AgentSecretRequest; waiting: boolean }) {
  const managed = useManagedAgent(props.request.agent_id);
  if (!managed.data)
    return (
      <SecretRequestCard
        asker={props.asker}
        answer={props.answer}
        expiresAt={props.expiresAt}
        state={props.waiting ? { kind: "notice" } : { kind: "settled", asked: props.request }}
      />
    );
  return <WaitingFor {...props} managedAgent={managed.data} />;
}

function WaitingFor({
  managedAgent,
  request,
  waiting,
  asker,
  answer,
  expiresAt,
}: AnswerSecretRequestProps & {
  managedAgent: ManagedAgentView;
  request: AgentSecretRequest;
  /** Still in the owner's requests; once not, it was answered or lapsed. */
  waiting: boolean;
}) {
  const { sealing, give, decline } = useSecretAnswers(managedAgent);
  return (
    <SecretRequestCard
      asker={asker}
      answer={answer}
      expiresAt={expiresAt}
      state={
        waiting || answer !== null
          ? { kind: "waiting", request, sealing, give, decline }
          : { kind: "settled", asked: request }
      }
    />
  );
}
