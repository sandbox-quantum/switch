import type { ChatApproval } from "@switch-console/switch-client/contracts/activity";
import {
  itemKey,
  type TurnActivity,
  toolDuration,
  toolState,
  turnTools,
} from "@switch-console/switch-client/model/activity-join";
import { presentTool } from "@switch-console/switch-client/model/tool-presentation";
import type { AgentActivity } from "@switch-console/switch-client/stores/chat-activity-store";
import { observer } from "mobx-react-lite";
import { useEffect, useState } from "react";
import { Chevron } from "../ui/icons";
import { ApprovalCard } from "./ApprovalCard";

function clock(ms: number): string {
  const seconds = Math.max(0, Math.round(ms / 1000));
  if (seconds < 60) return `0:${String(seconds).padStart(2, "0")}`;
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function took(ms: number): string {
  const seconds = Math.max(0, Math.round(ms / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  return seconds % 60 === 0 ? `${minutes}m` : `${minutes}m ${seconds % 60}s`;
}

function useNow(running: boolean): number {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [running]);
  return now;
}

/**
 * One turn of an agent's work as a thread with a node per step: what it did,
 * on what, how long, and whether it is running, done or failed. Open while
 * the agent works; folded to one line once it is done.
 */
export const WorkTrace = observer(function WorkTrace({
  activity,
  turn,
  last,
  requests,
  agentName,
  posted,
}: {
  activity: AgentActivity;
  turn: TurnActivity;
  /** This part carries the turn's state (an earlier part is finished steps only). */
  last: boolean;
  requests: ChatApproval[];
  agentName: string;
  /** Whether the agent posted anything in the room since the turn began. */
  posted: boolean;
}) {
  const running = last && (turn.status === "running" || turn.status === "queued");
  const failed = last && (turn.status === "error" || turn.status === "interrupted");
  const [open, setOpen] = useState<boolean | null>(null);
  const shown = open ?? running;
  const now = useNow(running);
  const steps = turnTools(turn);
  const started = Date.parse(turn.startedAt);
  const ended = Math.max(started, ...turn.items.map((item) => Date.parse(item.updatedAt)).filter(Number.isFinite));
  const silent = last && turn.status === "completed" && !posted;
  const said = turn.items.filter((item) => item.kind === "assistant-message" && item.text.trim()).at(-1)?.text ?? null;
  const count = `${steps.length} step${steps.length === 1 ? "" : "s"}`;
  const headline = running
    ? turn.status === "queued"
      ? "Waiting to start"
      : "Working on it"
    : failed
      ? `Stopped after ${count}`
      : steps.length === 0
        ? "Answered"
        : `Worked through ${count}`;
  if (!running && !failed && steps.length === 0 && requests.length === 0 && !silent) return null;

  return (
    <>
      <div className={`work${silent ? " silent" : ""}`} data-open={shown}>
        <button className="work-head" aria-expanded={shown} onClick={() => setOpen(!shown)}>
          {running ? <span className="pulse" aria-hidden="true" /> : failed ? <span className="dot-bad" aria-hidden="true" /> : <Chevron className="chev" />}
          {headline}
          <span className="dur">{running ? clock(now - started) : took(ended - started)}</span>
        </button>
        {shown && steps.length > 0 && (
          <ol className="steps">
            {steps.map((item) => {
              const state = toolState(item, turn.status);
              const presented = presentTool(item, activity.toolDetails.get(itemKey(item)) ?? null);
              const duration = toolDuration(item);
              return (
                <li key={item.itemId} className={`step ${state}`}>
                  <span className="node" aria-hidden="true" />
                  <span className="what">
                    <span className="verb">{presented.verb}</span>
                    {presented.subject && (presented.code ? <code>{presented.subject}</code> : <code>{presented.subject}</code>)}
                    {state === "failed" && item.text && <p className="step-said">{item.text.slice(0, 240)}</p>}
                  </span>
                  <time>{duration !== null ? took(duration) : state === "running" ? clock(now - Date.parse(item.createdAt)) : ""}</time>
                </li>
              );
            })}
          </ol>
        )}
        {silent && (
          <div className="work-foot">
            {agentName} finished without posting an answer to the room.
            {said && (
              <details>
                <summary>What it said only to itself</summary>
                <div className="said">{said}</div>
              </details>
            )}
          </div>
        )}
        {failed && turn.status === "error" && <div className="work-foot">The turn ended with an error before it finished.</div>}
      </div>
      {requests.map((request) => (
        <ApprovalCard key={request.requestId} activity={activity} approval={request} agentName={agentName} />
      ))}
    </>
  );
});
