import "@switch-console/chat-ui/theme.css";
import { AddressingPolicySetting } from "@switch-console/chat-ui/components/addressing-policy-setting";
import type { AddressingPolicy } from "@switch-console/chat-ui/contracts/switch-servers";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { useState } from "react";
import { useNavigate } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { type AgentDetail, updateAgentAddressingPolicy } from "../../data/api";
import { useAddressingChoices } from "./addressingChoices";

/** Who can talk to the agent, as Switch Console shows it, saved through the agent's addressing-policy route. */
export default function AgentAddressingSetting({
  agent,
  canEdit,
  onUpdated,
}: {
  agent: AgentDetail;
  canEdit: boolean;
  onUpdated: () => void;
}) {
  const navigate = useNavigate();
  const { user } = useAuth();
  const ownedByViewer = agent.owner_id !== null && agent.owner_id === user?.id;
  const { loadErrors, ...choices } = useAddressingChoices(ownedByViewer);
  // What was just written, shown until the agent is read again.
  const [written, setWritten] = useState<{ policy: AddressingPolicy | null; over: AgentDetail } | null>(null);
  const saved = written?.over === agent ? written.policy : agent.addressing_policy;

  return (
    <div className={`${SHARED_UI_CLASS} flex flex-col gap-2`}>
      <AddressingPolicySetting
        saved={saved}
        readOnly={!canEdit}
        ownedByViewer={ownedByViewer}
        host={{
          ...choices,
          onOpenMessagingApps: () => navigate("/settings/messaging-apps"),
          save: async (policy) => {
            await updateAgentAddressingPolicy(agent.id, policy);
            setWritten({ policy, over: agent });
            onUpdated();
          },
        }}
      />
      {canEdit && !agent.can_widen_addressing && (
        <span className="text-xs text-foreground-muted">
          Only its owner can let more people or agents talk to this agent. You can remove rules, or restrict it to
          its owner.
        </span>
      )}
      {loadErrors.map((message) => (
        <span key={message} role="alert" className="text-xs text-destructive">
          {message}
        </span>
      ))}
    </div>
  );
}
