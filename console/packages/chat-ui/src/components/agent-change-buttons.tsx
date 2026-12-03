import { useEffect, useState } from 'react';
import type { ChatAgentChange } from '../contracts/chats';
import { Button } from '../primitives/button';

/** How long Switch holds a change for its owner to confirm (`CONFIRM_SECONDS`). */
export const AGENT_CHANGE_CONFIRM_MS = 120_000;
/** How long a press waits for Switch's answer before its buttons may be pressed again. */
export const AGENT_CHANGE_ANSWER_MS = 8_000;

const msLeft = (sentAt: string) => AGENT_CHANGE_CONFIRM_MS - (Date.now() - Date.parse(sentAt));

/**
 * Approve and Drop under Switch's notice asking an owner to confirm a change an
 * agent asked for, drawn as an approval card draws its actions. A press sends
 * the command the notice says to type, with the request's nonce, so Switch
 * checks it exactly as a typed one. The buttons wait while it is answered:
 * Switch's answer that decided it (`settled`) takes their place, and any other
 * answer under the notice (`answers`, a refusal) gives them back, as does
 * hearing nothing for a few seconds. They go once the request has lapsed.
 */
export function AgentChangeButtons({
  change,
  sentAt,
  settled,
  answers,
  disabled,
  onSend,
}: {
  change: ChatAgentChange;
  sentAt: string;
  settled: string | null;
  /** How many of Switch's answers under the notice decided nothing. */
  answers: number;
  disabled: boolean;
  onSend: (body: string) => void;
}) {
  /** The `answers` count when the press was sent, while it waits for one more. */
  const [waitingFrom, setWaitingFrom] = useState<number | null>(null);
  const [lapsed, setLapsed] = useState(() => msLeft(sentAt) <= 0);
  useEffect(() => {
    if (lapsed) return;
    const timer = setTimeout(() => setLapsed(true), msLeft(sentAt));
    return () => clearTimeout(timer);
  }, [lapsed, sentAt]);
  useEffect(() => {
    if (waitingFrom === null) return;
    const timer = setTimeout(() => setWaitingFrom(null), AGENT_CHANGE_ANSWER_MS);
    return () => clearTimeout(timer);
  }, [waitingFrom]);
  const waiting = waitingFrom !== null && answers <= waitingFrom;
  if (settled !== null)
    return (
      <p data-testid="agent-change-settled" className="mt-2 text-xs text-foreground-muted">
        {settled}
      </p>
    );
  if (lapsed) return null;
  const press = (action: 'confirm' | 'drop') => {
    setWaitingFrom(answers);
    onSend(`!agent-change ${change.agentName} ${action} ${change.nonce}`);
  };
  return (
    <div className="mt-3 flex flex-wrap gap-2">
      <Button size="sm" disabled={disabled || waiting} onClick={() => press('confirm')}>
        Approve
      </Button>
      <Button
        variant="outline"
        size="sm"
        disabled={disabled || waiting}
        onClick={() => press('drop')}
      >
        Drop
      </Button>
    </div>
  );
}
