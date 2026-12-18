import type { ChatApproval } from "@switch-console/switch-client/contracts/activity";
import type { AgentActivity } from "@switch-console/switch-client/stores/chat-activity-store";
import { observer } from "mobx-react-lite";
import { useState } from "react";
import { usePlayground } from "../state/context";
import { describe } from "../switch";

/** A request the agent put to the people in the room, with its answers as buttons. */
export const ApprovalCard = observer(function ApprovalCard({
  activity,
  approval,
  agentName,
}: {
  activity: AgentActivity;
  approval: ChatApproval;
  agentName: string;
}) {
  const { toast } = usePlayground();
  const [busy, setBusy] = useState(false);
  const [picked, setPicked] = useState<Record<string, string[]>>({});
  const open = approval.state === "open";

  const answer = async (body: Parameters<AgentActivity["answer"]>[1]) => {
    setBusy(true);
    try {
      await activity.answer(approval, body);
    } catch (error) {
      toast(`The answer did not reach ${agentName}: ${describe(error)}`);
    } finally {
      setBusy(false);
    }
  };

  if (!open) {
    const chosen = approval.options.find((option) => option.id === approval.answer)?.label ?? approval.answer;
    return (
      <div className="ask settled">
        <p>
          <b>{approval.title}</b>{" "}
          <span className="muted">
            · {approval.state === "answered" ? `${chosen ?? "Answered"}${approval.answeredBy ? ` by ${approval.answeredBy}` : ""}` : approval.state}
          </span>
        </p>
      </div>
    );
  }

  return (
    <div className="ask" role="group" aria-label={`${agentName} asks`}>
      <p>
        <b>{approval.title || `${agentName} asks`}</b>
      </p>
      {approval.detail && <pre>{approval.detail}</pre>}
      {approval.questions.length > 0 ? (
        <>
          {approval.questions.map((question) => (
            <div key={question.id} className="question">
              <span>{question.prompt || question.title}</span>
              <div className="row">
                {question.options.map((option) => {
                  const selected = picked[question.id]?.includes(option.id) ?? false;
                  return (
                    <button
                      key={option.id}
                      className={`btn ${selected ? "" : "ghost"}`}
                      disabled={busy}
                      title={option.description ?? undefined}
                      onClick={() =>
                        setPicked((held) => ({
                          ...held,
                          [question.id]: question.multiSelect
                            ? selected
                              ? (held[question.id] ?? []).filter((id) => id !== option.id)
                              : [...(held[question.id] ?? []), option.id]
                            : [option.id],
                        }))
                      }
                    >
                      {option.label}
                    </button>
                  );
                })}
              </div>
            </div>
          ))}
          <div className="row">
            <button
              className="btn"
              disabled={busy || approval.questions.some((question) => !(picked[question.id]?.length))}
              onClick={() =>
                void answer({
                  answers: approval.questions.map((question) => ({
                    questionId: question.id,
                    selectedOptionIds: picked[question.id] ?? [],
                    customText: null,
                  })),
                })
              }
            >
              Send answer
            </button>
          </div>
        </>
      ) : (
        <div className="row">
          {approval.options.map((option, index) => (
            <button key={option.id} className={`btn ${index === 0 ? "" : "ghost"}`} disabled={busy} onClick={() => void answer({ answer: option.id })}>
              {option.label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
});
