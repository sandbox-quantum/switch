import type {
  ChatAgentChange,
  ChatAgentChangeSettled,
} from '@switch-console/switch-client/contracts/chats';
import { useEffect, useState } from 'react';
import { Button } from '../primitives/button';

/** How long a press waits for Switch's answer before its buttons may be pressed again. */
export const AGENT_CHANGE_ANSWER_MS = 8_000;

const localTime = (epochSeconds: number) =>
  new Date(epochSeconds * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

/**
 * The buttons under Switch's notice asking an owner to confirm a change an agent
 * asked for, for the state its latest answer (`state`) puts it in: Approve and
 * Drop, with when it expires, while it waits; Ask again once it expired; none
 * once it ended, when the notice's text says how. A press sends the command the
 * notice says to type, with the request's nonce, so Switch checks it exactly as
 * a typed one. The buttons wait while it is answered: an answer that moves the
 * notice on replaces them, and any other answer under the notice (`answers`, a
 * refusal) gives them back, as does hearing nothing for a few seconds. Approve
 * and Drop go once the request expires, before Switch says so. Only the owner
 * the notice names may press them (`ownedByViewer`); anyone else sees them
 * drawn as not pressable, with who can, as Switch would refuse the press.
 */
export function AgentChangeButtons({
  change,
  state,
  answers,
  disabled,
  ownedByViewer,
  onSend,
}: {
  change: ChatAgentChange;
  state: ChatAgentChangeSettled | null;
  /** How many of Switch's answers under the notice moved nothing on. */
  answers: number;
  disabled: boolean;
  /** Whether the viewer is the owner the notice names, who alone may press. */
  ownedByViewer: boolean;
  onSend: (body: string) => void;
}) {
  const waiting = state === null || state.state === 'waiting';
  const expiresAt = state?.expiresAt ?? change.expiresAt;
  const stateKey = `${state?.state ?? 'waiting'}:${expiresAt}`;
  /** The state and `answers` count when a press was sent, while it waits for one more. */
  const [pressed, setPressed] = useState<{ stateKey: string; answers: number } | null>(null);
  /** The expiry the request was last seen to pass, which redraws it without Approve and Drop. */
  const [passed, setPassed] = useState<number | null>(null);
  const lapsed = passed === expiresAt || Date.now() >= expiresAt * 1000;
  useEffect(() => {
    if (!waiting || lapsed) return;
    const timer = setTimeout(() => setPassed(expiresAt), expiresAt * 1000 - Date.now());
    return () => clearTimeout(timer);
  }, [waiting, lapsed, expiresAt]);
  useEffect(() => {
    if (pressed === null) return;
    const timer = setTimeout(() => setPressed(null), AGENT_CHANGE_ANSWER_MS);
    return () => clearTimeout(timer);
  }, [pressed]);
  const answering = pressed !== null && pressed.stateKey === stateKey && answers <= pressed.answers;
  const locked = disabled || answering || !ownedByViewer;
  const onlyOwner = ownedByViewer ? undefined : `Only ${change.ownerName} can answer this`;
  const press = (action: 'confirm' | 'drop' | 'again') => {
    setPressed({ stateKey, answers });
    onSend(`!agent-change ${change.agentName} ${action} ${change.nonce}`);
  };
  if (waiting && !lapsed)
    return (
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <Button size="sm" disabled={locked} title={onlyOwner} onClick={() => press('confirm')}>
          Approve
        </Button>
        <Button
          variant="outline"
          size="sm"
          disabled={locked}
          title={onlyOwner}
          onClick={() => press('drop')}
        >
          Drop
        </Button>
        <span data-testid="agent-change-expiry" className="text-xs text-foreground-muted">
          expires at {localTime(expiresAt)}
        </span>
        {onlyOwner && <span className="text-xs text-foreground-muted">· {onlyOwner}</span>}
      </div>
    );
  if (state?.state === 'expired')
    return (
      <div className="mt-3 flex flex-wrap gap-2">
        <Button size="sm" disabled={locked} title={onlyOwner} onClick={() => press('again')}>
          Ask again
        </Button>
        {onlyOwner && (
          <span className="self-center text-xs text-foreground-muted">{onlyOwner}</span>
        )}
      </div>
    );
  return null;
}
