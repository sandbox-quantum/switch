import { failureText } from '@switch-console/switch-client/model/failures';
import { KeyRound, TriangleAlert } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import type {
  AgentSecretRequest,
  GiveAgentSecretInput,
  SecretAnswerResult,
} from '../contracts/agent-secrets';
import { Alert, AlertDescription } from '../primitives/alert';
import { Button } from '../primitives/button';
import { RelativeTime } from '../primitives/relative-time';
import { Spinner } from '../primitives/spinner';
import { inferDelivery, SecretValueField, UNTOLD } from './agent-secrets-tab';
import type { RequestAsker } from './chat-approval-card';

/** How Switch's word to the agent says a request was answered, and when. */
export type SecretRequestAnswer = { state: 'granted' | 'declined'; at: string };

/** What a request asked for, which only its owner's app knows. */
export type SecretRequestAsked = Pick<AgentSecretRequest, 'name' | 'purpose'>;

/**
 * What the person reading the chat can do about the request: nothing (it is
 * not theirs to answer, or that is not known yet), see that it waits no more
 * (and what it asked for, when the app still knows), or answer it. `sealing`
 * is the app's, as the Secrets section takes it.
 */
export type SecretRequestState =
  | { kind: 'notice' }
  | { kind: 'settled'; asked: SecretRequestAsked | null }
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
 * An agent's request for a secret as the chat shows it, from Switch's notice:
 * who asked, and for its owner while it waits, the name, the purpose and a
 * form to give it right there. The value is sealed by the app as the Secrets
 * section's Give does, kept in this card's state only until `give` settles,
 * and never shown again. Once answered it says how, never the value. Anyone
 * else sees who asked and how it stands: the name and purpose are the owner's.
 */
export function SecretRequestCard({
  asker,
  answer,
  expiresAt,
  state,
}: {
  asker: RequestAsker;
  /** How Switch's answer in the chat says it ended; null while none does. */
  answer: SecretRequestAnswer | null;
  /** When the request lapses, as the notice says. */
  expiresAt: string | null;
  state: SecretRequestState;
}) {
  const [answered, setAnswered] = useState<SecretRequestAnswer | null>(null);
  const [untold, setUntold] = useState(false);
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const owner = asker.ownerName ?? 'its owner';
  const ended = answered ?? answer;
  const request = state.kind === 'waiting' && ended === null ? state : null;
  const asked =
    state.kind === 'waiting' ? state.request : state.kind === 'settled' ? state.asked : null;
  const run = async (
    action: () => Promise<SecretAnswerResult>,
    outcome: SecretRequestAnswer['state'],
    fallback: string
  ) => {
    setBusy(true);
    setError(null);
    try {
      const result = await action();
      setUntold(result.agentTold === false);
      setAnswered({ state: outcome, at: new Date().toISOString() });
    } catch (failure) {
      setError(failureText(failure, fallback));
    } finally {
      setValue('');
      setBusy(false);
    }
  };

  let body: ReactNode;
  if (ended)
    body = (
      <p className="mt-2 text-xs text-foreground-muted">
        {ended.state === 'granted' ? 'Given' : 'Declined'} by {owner} ·{' '}
        <RelativeTime value={ended.at} />
      </p>
    );
  else if (lapsed(request ? request.request.expires_at : expiresAt))
    body = <p className="mt-2 text-xs text-foreground-muted">Expired</p>;
  else if (state.kind === 'settled')
    body = <p className="mt-2 text-xs text-foreground-muted">Answered</p>;
  else if (!request)
    body = <p className="mt-2 text-xs text-foreground-muted">Waiting for {owner}</p>;
  else if (!request.sealing.ready) body = <div className="mt-3">{request.sealing.note}</div>;
  else {
    const { request: asked, give, decline } = request;
    body = (
      <form
        className="mt-3 space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          if (value !== '' && !busy)
            void run(
              () =>
                give({
                  name: asked.name,
                  value,
                  note: asked.purpose,
                  expiresAt: null,
                  delivery: inferDelivery(value),
                }),
              'granted',
              `Could not give ${asked.name}.`
            );
        }}
      >
        <SecretValueField
          id={`secret-request-${asked.request_id}`}
          name={asked.name}
          value={value}
          onChange={setValue}
        />
        {error && (
          <p role="alert" className="text-sm text-foreground-destructive">
            {error}
          </p>
        )}
        <div className="flex flex-wrap gap-2">
          <Button type="submit" size="sm" disabled={value === '' || busy}>
            {busy && <Spinner className="size-3.5" />}
            Give
          </Button>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={() =>
              void run(
                () => decline(asked.request_id),
                'declined',
                `Could not decline ${asked.name}.`
              )
            }
          >
            Decline
          </Button>
        </div>
      </form>
    );
  }

  return (
    <section className="rounded-xl border border-border bg-background-1 p-4">
      <p className="flex items-center gap-1.5 text-xs text-foreground-muted">
        <KeyRound className="size-3.5 shrink-0" />
        <span>
          <span className="font-medium text-foreground">{asker.name}</span> asked for a secret
          {asker.ownedByViewer ? ' · your agent' : asker.ownerName && ` · owned by ${owner}`}
        </span>
      </p>
      {asked && (
        <>
          <code className="mt-2 block font-mono text-sm">{asked.name}</code>
          <p className="mt-1 text-sm [overflow-wrap:anywhere] text-foreground-muted">
            {asked.purpose}
          </p>
        </>
      )}
      {body}
      {untold && (
        <Alert variant="warning" className="mt-3">
          <TriangleAlert />
          <AlertDescription>{UNTOLD}</AlertDescription>
        </Alert>
      )}
    </section>
  );
}
