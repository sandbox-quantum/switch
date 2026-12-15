import { KeyRound, TriangleAlert } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import type {
  AgentSecretRequest,
  GiveAgentSecretInput,
  SecretAnswerResult,
} from '../contracts/agent-secrets';
import { failureText } from '../model/failures';
import { Alert, AlertDescription } from '../primitives/alert';
import { Badge } from '../primitives/badge';
import { Button } from '../primitives/button';
import { Spinner } from '../primitives/spinner';
import { inferDelivery, SecretValueField, UNTOLD } from './agent-secrets-tab';

/** How a request ended: answered with no word of how (the agent was not told, say), too. */
export type SecretRequestOutcome = 'granted' | 'declined' | 'expired' | 'answered';

const OUTCOME_LABEL: Record<SecretRequestOutcome, string> = {
  granted: 'Given',
  declined: 'Declined',
  expired: 'Expired',
  answered: 'Answered',
};

/**
 * What the person reading the chat can do about the request: nothing (it is
 * not theirs to answer, or that is not known yet), see that it waits no more,
 * or answer it. `sealing` is the app's, as the Secrets section takes it.
 */
export type SecretRequestState =
  | { kind: 'notice' }
  | { kind: 'settled' }
  | {
      kind: 'waiting';
      request: AgentSecretRequest;
      sealing: { ready: boolean; note: ReactNode };
      give: (input: GiveAgentSecretInput) => Promise<SecretAnswerResult>;
      decline: (requestId: string) => Promise<SecretAnswerResult>;
    };

function lapsed(expiresAt: string | null): boolean {
  return expiresAt !== null && new Date(expiresAt) <= new Date();
}

/**
 * Switch's notice that an agent asked its owner for a secret, and for the
 * owner a form to give it right there: the value is sealed by the app as the
 * Secrets section's Give does, kept in this card's state only until `give`
 * settles, and never shown again. Once answered it says how, never the value.
 */
export function SecretRequestCard({
  notice,
  outcome,
  expiresAt,
  state,
}: {
  notice: ReactNode;
  /** How Switch's answer in the chat says it ended; null while none does. */
  outcome: 'granted' | 'declined' | null;
  /** When the request lapses, as the notice says; null when it does not say. */
  expiresAt: string | null;
  state: SecretRequestState;
}) {
  const [answered, setAnswered] = useState<'granted' | 'declined' | null>(null);
  const [untold, setUntold] = useState(false);
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const plain = <div className="text-center text-xs text-foreground-muted">{notice}</div>;
  if (state.kind === 'notice') return plain;
  const ended: SecretRequestOutcome | null =
    answered ??
    outcome ??
    (state.kind === 'settled'
      ? lapsed(expiresAt)
        ? 'expired'
        : 'answered'
      : lapsed(state.request.expires_at)
        ? 'expired'
        : null);
  if (ended !== null || state.kind !== 'waiting')
    return (
      <div className="flex flex-col items-center gap-1.5 text-center text-xs text-foreground-muted">
        {notice}
        <Badge variant={ended === 'granted' ? 'outline' : 'secondary'}>
          <KeyRound className="size-3" />
          {OUTCOME_LABEL[ended ?? 'answered']}
        </Badge>
        {untold && (
          <Alert variant="warning" className="text-left">
            <TriangleAlert />
            <AlertDescription>{UNTOLD}</AlertDescription>
          </Alert>
        )}
      </div>
    );

  const { request, sealing, give, decline } = state;
  if (!sealing.ready)
    return (
      <div className="flex flex-col items-center gap-1.5 text-center text-xs text-foreground-muted">
        {notice}
        <div className="text-left">{sealing.note}</div>
      </div>
    );
  const run = async (
    action: () => Promise<SecretAnswerResult>,
    outcomeOf: 'granted' | 'declined',
    fallback: string
  ) => {
    setBusy(true);
    setError(null);
    try {
      const result = await action();
      setUntold(result.agentTold === false);
      setAnswered(outcomeOf);
    } catch (failure) {
      setError(failureText(failure, fallback));
    } finally {
      setValue('');
      setBusy(false);
    }
  };
  const submit = () =>
    run(
      () =>
        give({
          name: request.name,
          value,
          note: request.purpose,
          expiresAt: null,
          delivery: inferDelivery(value),
        }),
      'granted',
      `Could not give ${request.name}.`
    );

  return (
    <div className="space-y-3 rounded-xl border border-border bg-background-1 px-4 py-3 text-left text-sm">
      <div className="text-xs text-foreground-muted">{notice}</div>
      <div className="flex items-start gap-3">
        <KeyRound className="mt-0.5 size-4 shrink-0 text-foreground-muted" />
        <div className="min-w-0 flex-1 space-y-0.5">
          <code className="font-mono">{request.name}</code>
          <p className="[overflow-wrap:anywhere]">{request.purpose}</p>
        </div>
      </div>
      <form
        className="space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          if (value !== '' && !busy) void submit();
        }}
      >
        <SecretValueField
          id={`secret-request-${request.request_id}`}
          name={request.name}
          value={value}
          onChange={setValue}
        />
        {error && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={() =>
              void run(
                () => decline(request.request_id),
                'declined',
                `Could not decline ${request.name}.`
              )
            }
          >
            Decline
          </Button>
          <Button type="submit" size="sm" disabled={value === '' || busy}>
            {busy && <Spinner className="size-3.5" />}
            Give
          </Button>
        </div>
      </form>
    </div>
  );
}
