import "@switch-console/chat-ui/theme.css";
import { AddressingPolicySetting } from "@switch-console/chat-ui/components/addressing-policy-setting";
import type { AddressingPolicy } from "@switch-console/chat-ui/contracts/switch-servers";
import { parseRuleSuggestion, RULE_SUGGESTION_PARAMS } from "@switch-console/chat-ui/model/console-links";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { useState } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { useAuth } from "../../data/AuthContext";
import type { AgentDetail } from "@switch-console/switch-client/contracts/agents";
import { agentDirectory } from "../../data/clients";
import { useAddressingChoices } from "./addressingChoices";

const SUGGESTION_KEYS = Object.values(RULE_SUGGESTION_PARAMS);

/** Who can talk to the agent, as Switch Console shows it, saved through the agent's addressing-policy route.
 *
 * A rule suggested in the address (`allow_user`, `allow_username`,
 * `allow_agent`, `in_room`, as a Console `agent-rule` link carries them) is
 * shown as a draft to save or discard, and leaves the address once it is. */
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
  const [params, setParams] = useSearchParams();
  const ownedByViewer = agent.owner_id !== null && agent.owner_id === user?.id;
  const { loadErrors, ...choices } = useAddressingChoices(ownedByViewer);
  // What was just written, shown until the agent is read again.
  const [written, setWritten] = useState<{ policy: AddressingPolicy | null; over: AgentDetail } | null>(null);
  const saved = written?.over === agent ? written.policy : agent.addressing_policy;

  const suggested = SUGGESTION_KEYS.some((key) => params.has(key)) ? parseRuleSuggestion(params) : null;
  const clearSuggestion = () =>
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        for (const key of SUGGESTION_KEYS) next.delete(key);
        return next;
      },
      { replace: true },
    );

  return (
    <div className={`${SHARED_UI_CLASS} flex flex-col gap-2`}>
      <AddressingPolicySetting
        saved={saved}
        readOnly={!canEdit}
        ownedByViewer={ownedByViewer}
        suggestion={suggested}
        onSuggestionDone={clearSuggestion}
        host={{
          ...choices,
          canWiden: agent.can_widen_addressing,
          onOpenMessagingApps: () => navigate("/settings/messaging-apps"),
          save: async (policy) => {
            await agentDirectory.setAddressingPolicy(agent.id, policy);
            setWritten({ policy, over: agent });
            onUpdated();
          },
        }}
      />
      {/* While a link suggests a rule, its refusal gives this reason instead. */}
      {canEdit && !agent.can_widen_addressing && suggested?.ok !== true && (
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
