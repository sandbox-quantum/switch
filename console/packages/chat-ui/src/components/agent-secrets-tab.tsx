import { useQuery } from '@tanstack/react-query';
import { TriangleAlert } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import type {
  AgentSecret,
  AgentSecretDelivery,
  AgentSecretGrant,
  AgentSecretRequest,
  GiveAgentSecretInput,
  SecretAnswerResult,
  SecretDelivery,
  SecretExpiryChange,
} from '../contracts/agent-secrets';
import { failureText } from '../model/failures';
import { AbsoluteTime } from '../primitives/absolute-time';
import { Alert, AlertDescription } from '../primitives/alert';
import { Button } from '../primitives/button';
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../primitives/dialog';
import { Field, FieldDescription, FieldError, FieldLabel } from '../primitives/field';
import { Input } from '../primitives/input';
import { RelativeTime } from '../primitives/relative-time';
import { SegmentedControl } from '../primitives/segmented-control';
import { Spinner } from '../primitives/spinner';
import type { AgentConnectionsRead } from './agent-connections-tab';
import { InlineEditableText } from './inline-editable-text';
import { ServerPage, ServerTableEmpty } from './server-page';

const DELIVERIES: readonly { value: SecretDelivery; label: string }[] = [
  { value: 'env', label: 'Environment variable' },
  { value: 'file', label: 'File' },
  { value: 'hidden', label: 'Hidden MCP server' },
];
const DEFAULT_SESSION_HOURS = 24;
export const UNTOLD =
  'Your answer was saved, but the agent could not be told; it will see it in list_my_secrets.';
const MAX_SESSION_HOURS = 30 * 24;

function deliveryText(grant: AgentSecretGrant): string {
  if (grant.delivery === 'hidden') return `Hidden: ${grant.scope.url ?? 'MCP server'}`;
  return grant.delivery === 'env' ? 'Environment variable' : 'File';
}

/**
 * The warnings the owner reads before giving a secret: who else could reach
 * it through the agent, the machine or the model, and how long it lasts.
 */
export function secretWarnings(input: {
  agentName: string;
  delivery: SecretDelivery;
  addressingOpen: boolean;
  cloud: boolean;
  expires: boolean;
}): string[] {
  return [
    input.delivery !== 'hidden'
      ? `${input.agentName}'s model can read this value and could leak it. Hidden keeps it out of the agent's environment, its files and the model's context.`
      : `Hidden keeps the value out of ${input.agentName}'s environment, its files and the model's context, but a shell running as the same OS user can still read it, and the agent can make the server do anything the key allows: give it a narrowly scoped key.`,
    input.addressingOpen
      ? `Others who can address ${input.agentName} can ask it to use the secret.`
      : null,
    input.cloud ? 'Whoever runs this cloud machine can read its secrets.' : null,
    input.expires
      ? null
      : 'This key never expires, and only rotating it at its vendor ends it: prefer short-lived keys.',
  ].filter((warning) => warning !== null);
}

const EXPIRY_NOTE =
  'An expiry only stops Switch delivering it. It does not revoke the key at its vendor: rotate it there.';

/** An ISO time as a `datetime-local` input shows it, in this computer's zone; empty for none. */
function localInput(iso: string | null): string {
  if (!iso) return '';
  const at = new Date(iso);
  return new Date(at.getTime() - at.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

type Confirm = {
  title: string;
  description: string;
  action: string;
  /** Asks for a new expiry too, starting from this `datetime-local` value. */
  expiry?: string;
  /** Resolves to what to tell the owner it did, if anything. */
  run: (expiry: string) => Promise<string | void>;
};

/**
 * An agent's Secrets section, for its owner: the secrets given to it, a form
 * to give one, and when its sessions were delivered them. The app reads and
 * changes them; a change resolves once what is shown is read again. Sealing
 * is the app's: `sealing.ready` says it has a key it may seal to, and
 * `sealing.note` shows which.
 */
export function AgentSecretsTab({
  agentId,
  agentName,
  machineName,
  cloud,
  addressingOpen,
  secrets,
  deliveries,
  requests,
  sealing,
  checkName,
  give,
  revoke,
  setNote,
  setExpiry,
  deleteSecret,
  declineRequest,
}: {
  agentId: string;
  agentName: string;
  /** Null when the agent runs on no machine, so there is no key to seal to. */
  machineName: string | null;
  cloud: boolean;
  /** Whether anyone besides its owner may address the agent. */
  addressingOpen: boolean;
  /** Null when the server keeps no agent secrets. */
  secrets: AgentConnectionsRead<AgentSecret[] | null>;
  deliveries: AgentConnectionsRead<AgentSecretDelivery[]>;
  /** The secrets the owner's agents asked for; null when the server takes no requests. */
  requests: AgentConnectionsRead<AgentSecretRequest[] | null>;
  sealing: { ready: boolean; note: ReactNode };
  /** Why a name cannot carry a secret, or null. */
  checkName: (name: string) => Promise<string | null>;
  give: (input: GiveAgentSecretInput) => Promise<SecretAnswerResult>;
  revoke: (secretId: string) => Promise<void>;
  setNote: (secretId: string, note: string) => Promise<void>;
  setExpiry: (secretId: string, expiresAt: string | null) => Promise<SecretExpiryChange>;
  deleteSecret: (secretId: string) => Promise<void>;
  declineRequest: (requestId: string) => Promise<SecretAnswerResult>;
}) {
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [answering, setAnswering] = useState<AgentSecretRequest | null>(null);
  const [untold, setUntold] = useState(false);
  const answered = (result: SecretAnswerResult) => setUntold(result.agentTold === false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [expiry, setExpiryInput] = useState('');
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const act = (run: () => Promise<string | void>, fallback: string) => {
    setActionError(null);
    setNotice(null);
    run().then(
      (said) => setNotice(said || null),
      (error: unknown) => setActionError(failureText(error, fallback))
    );
  };
  const ask = (next: Confirm) => {
    setConfirm(next);
    setExpiryInput(next.expiry ?? '');
    setConfirmOpen(true);
  };
  const secretDetails = (secret: AgentSecret) => (
    <>
      <code className="block font-mono">{secret.name}</code>
      <NoteText
        note={secret.note}
        onCommit={(note) => act(() => setNote(secret.id, note), 'Could not change the note.')}
      />
    </>
  );
  const expiryText = (secret: AgentSecret) =>
    secret.expires_at ? (
      <>
        expires <AbsoluteTime value={secret.expires_at} includeYear />
      </>
    ) : (
      'never expires'
    );
  const secretActions = (secret: AgentSecret) => (
    <>
      <Button
        size="sm"
        variant="outline"
        onClick={() =>
          ask({
            title: `Change when ${secret.name} expires?`,
            description: `The expiry is sealed with the value, so changing it revokes ${secret.name} from every agent that holds it, and each must be given it again. ${EXPIRY_NOTE}`,
            action: 'Change expiry',
            expiry: localInput(secret.expires_at),
            run: async (next) => {
              const changed = await setExpiry(
                secret.id,
                next ? new Date(next).toISOString() : null
              );
              return changed.message ?? `${secret.name}'s expiry changed. No agent held it.`;
            },
          })
        }
      >
        Expiry
      </Button>
      <Button
        size="sm"
        variant="destructive"
        onClick={() =>
          ask({
            title: `Delete ${secret.name}?`,
            description: `It is revoked from every agent it was given to, not only ${agentName}, and gone from Switch.`,
            action: 'Delete',
            run: () => deleteSecret(secret.id),
          })
        }
      >
        Delete
      </Button>
    </>
  );

  const page = (children: ReactNode) => (
    <ServerPage
      width={900}
      title="Secrets"
      description={`Your own keys and passwords, sealed on this computer to the key of the machine ${agentName} runs on. Switch keeps only ciphertext.`}
    >
      {children}
    </ServerPage>
  );
  if (secrets.isPending)
    return page(
      <p className="flex items-center gap-2 text-sm">
        <Spinner /> Loading your secrets…
      </p>
    );
  if (secrets.isError)
    return page(
      <p role="alert" className="text-sm text-destructive">
        {failureText(secrets.error, 'Could not load your secrets.')}
      </p>
    );
  if (!secrets.data)
    return page(
      <p className="text-sm text-foreground-muted">
        This Switch server keeps no agent secrets. Update it to give {agentName} one.
      </p>
    );
  const owned = secrets.data;
  const given = owned.flatMap((secret) =>
    secret.grants.filter((grant) => grant.agent_id === agentId).map((grant) => ({ secret, grant }))
  );
  const ungranted = owned.filter((secret) => secret.grants.length === 0);
  const asked = (requests.data ?? []).filter((request) => request.agent_id === agentId);
  // shortcut: only this agent's among the owner's newest 200 deliveries; page the log when that is too few.
  const delivered = (deliveries.data ?? []).filter((delivery) => delivery.agent_id === agentId);

  return page(
    <>
      {requests.isError && (
        <p role="alert" className="text-sm text-destructive">
          {failureText(requests.error, 'Could not load what your agents asked for.')}
        </p>
      )}
      {untold && (
        <Alert variant="warning">
          <TriangleAlert />
          <AlertDescription>{UNTOLD}</AlertDescription>
        </Alert>
      )}
      {asked.length > 0 && (
        <section className="space-y-2">
          <h3 className="text-sm font-medium">Requests</h3>
          <ul className="divide-y divide-border rounded-lg border border-border">
            {asked.map((request) => (
              <li key={request.request_id} className="flex items-start gap-3 px-3 py-2 text-sm">
                <div className="min-w-0 flex-1 space-y-0.5">
                  <code className="font-mono">{request.name}</code>
                  <p className="[overflow-wrap:anywhere]">{request.purpose}</p>
                  <p className="text-xs text-foreground-muted">
                    Wants it {request.delivery} · asked{' '}
                    <RelativeTime value={request.requested_at} />
                  </p>
                </div>
                <Button size="sm" variant="outline" onClick={() => setAnswering(request)}>
                  Give
                </Button>
                <Button
                  size="sm"
                  variant="destructive"
                  onClick={() =>
                    act(
                      async () => answered(await declineRequest(request.request_id)),
                      `Could not decline ${request.name}.`
                    )
                  }
                >
                  Decline
                </Button>
              </li>
            ))}
          </ul>
        </section>
      )}

      <section className="space-y-2">
        <h3 className="text-sm font-medium">Given to {agentName}</h3>
        {actionError && (
          <p role="alert" className="text-sm text-destructive">
            {actionError}
          </p>
        )}
        {notice && (
          <p role="status" className="text-sm text-foreground-muted">
            {notice}
          </p>
        )}
        {given.length === 0 ? (
          <ServerTableEmpty>{agentName} has no secrets.</ServerTableEmpty>
        ) : (
          <ul className="divide-y divide-border rounded-lg border border-border">
            {given.map(({ secret, grant }) => (
              <li key={grant.grant_id} className="flex items-start gap-3 px-3 py-2 text-sm">
                <div className="min-w-0 flex-1 space-y-0.5">
                  {secretDetails(secret)}
                  <p className="text-xs [overflow-wrap:anywhere] text-foreground-muted">
                    {deliveryText(grant)} · {expiryText(secret)} · given{' '}
                    <RelativeTime value={grant.updated_at} />
                  </p>
                </div>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() =>
                    ask({
                      title: `Revoke ${secret.name}?`,
                      description: `${agentName}'s next sessions do not get it, and running ones that hold it are ended within about 30 seconds. Copies it made may remain: rotate the key if that matters.`,
                      action: 'Revoke',
                      run: () => revoke(secret.id),
                    })
                  }
                >
                  Revoke
                </Button>
                {secretActions(secret)}
              </li>
            ))}
          </ul>
        )}
      </section>

      {ungranted.length > 0 && (
        <section className="space-y-2">
          <h3 className="text-sm font-medium">Not given to any agent</h3>
          <ul className="divide-y divide-border rounded-lg border border-border">
            {ungranted.map((secret) => (
              <li key={secret.id} className="flex items-start gap-3 px-3 py-2 text-sm">
                <div className="min-w-0 flex-1 space-y-0.5">
                  {secretDetails(secret)}
                  <p className="text-xs text-foreground-muted">{expiryText(secret)}</p>
                </div>
                {secretActions(secret)}
              </li>
            ))}
          </ul>
        </section>
      )}

      <GiveSecretForm
        key={answering?.request_id ?? 'new'}
        prefill={answering}
        agentName={agentName}
        machineName={machineName}
        cloud={cloud}
        addressingOpen={addressingOpen}
        owned={owned}
        sealing={sealing}
        checkName={checkName}
        give={async (input) => answered(await give(input))}
      />

      <section className="space-y-2">
        <h3 className="text-sm font-medium">Deliveries</h3>
        {deliveries.isError ? (
          <p role="alert" className="text-sm text-destructive">
            {failureText(deliveries.error, 'Could not load the delivery log.')}
          </p>
        ) : deliveries.isPending ? (
          <p className="flex items-center gap-2 text-sm">
            <Spinner /> Loading the delivery log…
          </p>
        ) : delivered.length === 0 ? (
          <ServerTableEmpty>No session of {agentName} was delivered a secret yet.</ServerTableEmpty>
        ) : (
          <ul className="divide-y divide-border rounded-lg border border-border">
            {delivered.map((delivery) => (
              <li key={delivery.id} className="flex items-center gap-3 px-3 py-1.5 text-sm">
                <code className="font-mono">{delivery.secret_name}</code>
                <span className="min-w-0 flex-1 truncate text-xs text-foreground-muted">
                  session <code className="font-mono">{delivery.session_id}</code>
                </span>
                <RelativeTime value={delivery.delivered_at} className="text-xs" />
              </li>
            ))}
          </ul>
        )}
      </section>

      <Dialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{confirm?.title}</DialogTitle>
          </DialogHeader>
          <DialogContentArea>
            <DialogDescription>{confirm?.description}</DialogDescription>
            {confirm?.expiry !== undefined && (
              <Field className="mt-3">
                <FieldLabel htmlFor="secret-new-expiry">Expires (empty for never)</FieldLabel>
                <Input
                  id="secret-new-expiry"
                  type="datetime-local"
                  value={expiry}
                  onChange={(event) => setExpiryInput(event.target.value)}
                />
              </Field>
            )}
          </DialogContentArea>
          <DialogFooter>
            <DialogClose render={<Button variant="outline" size="sm" />}>Cancel</DialogClose>
            <Button
              size="sm"
              variant="destructive"
              onClick={() => {
                setConfirmOpen(false);
                if (confirm)
                  act(() => confirm.run(expiry), `Could not ${confirm.action.toLowerCase()}.`);
              }}
            >
              {confirm?.action}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

function NoteText({ note, onCommit }: { note: string; onCommit: (note: string) => void }) {
  const [draft, setDraft] = useState(note);
  return (
    <InlineEditableText
      value={draft}
      placeholder="Add a note"
      mutedPlaceholder
      label="Note"
      className="text-xs text-foreground-muted"
      onChange={setDraft}
      onCommit={(value) => {
        if (value !== note) onCommit(value);
      }}
    />
  );
}

/**
 * Gives the agent a secret. The value lives in this form's state only until
 * it is handed to `give`, and is cleared once that settles, either way; it
 * is never kept in a query or mutation cache.
 */
function GiveSecretForm({
  prefill,
  agentName,
  machineName,
  cloud,
  addressingOpen,
  owned,
  sealing,
  checkName,
  give,
}: {
  /** The request this form answers, whose name, purpose and wanted delivery it starts from. */
  prefill: AgentSecretRequest | null;
  agentName: string;
  machineName: string | null;
  cloud: boolean;
  addressingOpen: boolean;
  owned: AgentSecret[];
  sealing: { ready: boolean; note: ReactNode };
  checkName: (name: string) => Promise<string | null>;
  give: (input: GiveAgentSecretInput) => Promise<void>;
}) {
  const [name, setName] = useState(prefill?.name ?? '');
  const [value, setValue] = useState('');
  const [note, setNoteText] = useState(prefill?.purpose ?? '');
  const [delivery, setDelivery] = useState<SecretDelivery>(
    prefill?.delivery === 'hidden' ? 'hidden' : 'env'
  );
  const [url, setUrl] = useState('');
  const [headerName, setHeaderName] = useState('Authorization');
  const [template, setTemplate] = useState<string | null>(null);
  const [expiry, setExpiry] = useState('');
  const [hours, setHours] = useState(String(DEFAULT_SESSION_HOURS));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);

  const trimmed = name.trim();
  const nameCheck = useQuery({
    queryKey: ['secret-name-problem', trimmed],
    queryFn: () => checkName(trimmed),
    enabled: trimmed !== '',
    staleTime: Infinity,
  });
  const nameProblem = nameCheck.data ? `${trimmed} ${nameCheck.data}.` : null;
  const existing = owned.find((secret) => secret.name === trimmed) ?? null;
  const headerTemplate = template ?? `Bearer {${trimmed || 'NAME'}}`;
  const sessionHours = Number(hours);
  const hoursValid =
    Number.isInteger(sessionHours) && sessionHours >= 1 && sessionHours <= MAX_SESSION_HOURS;
  const templateValid = headerTemplate.includes(`{${trimmed}}`);
  const expires = existing ? existing.expires_at !== null : expiry !== '';
  const warnings = secretWarnings({ agentName, delivery, addressingOpen, cloud, expires });
  const complete =
    trimmed !== '' &&
    nameCheck.data === null &&
    value !== '' &&
    hoursValid &&
    (delivery !== 'hidden' || (url.trim() !== '' && headerName.trim() !== '' && templateValid));
  const canGive = machineName !== null && sealing.ready && complete && !busy;

  const submit = async () => {
    setBusy(true);
    setError(null);
    setDone(null);
    try {
      await give({
        name: trimmed,
        value,
        note: existing ? existing.note : note,
        expiresAt: existing ? existing.expires_at : expiry ? new Date(expiry).toISOString() : null,
        delivery,
        sessionMaxSeconds: sessionHours * 3600,
        hidden: delivery === 'hidden' ? { url, headerName, headerTemplate } : null,
      });
      setDone(`${trimmed} was given to ${agentName}. Its next session gets it.`);
      setName('');
      setNoteText('');
      setUrl('');
      setTemplate(null);
      setExpiry('');
      setHours(String(DEFAULT_SESSION_HOURS));
    } catch (failure) {
      setError(failureText(failure, `Could not give ${trimmed} to ${agentName}.`));
    } finally {
      setValue('');
      setBusy(false);
    }
  };

  return (
    <section className="space-y-3">
      <h3 className="text-sm font-medium">Give {agentName} a secret</h3>
      {machineName === null && (
        <p role="alert" className="text-sm text-foreground-muted">
          {agentName} runs on no machine, so there is no key to seal a secret to. Place it on a
          machine first.
        </p>
      )}
      <form
        className="space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          if (canGive) void submit();
        }}
      >
        <Field>
          <FieldLabel htmlFor="secret-name">Name</FieldLabel>
          <Input
            id="secret-name"
            value={name}
            placeholder="EXAMPLE_API_KEY"
            autoComplete="off"
            spellCheck={false}
            aria-invalid={nameProblem !== null}
            onChange={(event) => setName(event.target.value)}
          />
          {nameProblem ? (
            <FieldError>{nameProblem}</FieldError>
          ) : existing ? (
            <FieldDescription>
              You already have {existing.name}; it is given with its own note and expiry (
              {existing.expires_at ? (
                <AbsoluteTime value={existing.expires_at} includeYear />
              ) : (
                'never'
              )}
              ).
            </FieldDescription>
          ) : (
            <FieldDescription>The variable or file name the agent sees it as.</FieldDescription>
          )}
        </Field>
        <Field>
          <FieldLabel htmlFor="secret-value">Value</FieldLabel>
          <Input
            id="secret-value"
            type="password"
            value={value}
            autoComplete="off"
            onChange={(event) => setValue(event.target.value)}
          />
          <FieldDescription>
            Sealed on this computer to the machine’s key. Switch never sees it.
          </FieldDescription>
        </Field>
        {!existing && (
          <Field>
            <FieldLabel htmlFor="secret-note">Note</FieldLabel>
            <Input
              id="secret-note"
              value={note}
              placeholder="What it is for"
              onChange={(event) => setNoteText(event.target.value)}
            />
          </Field>
        )}
        <Field>
          <FieldLabel>How {agentName} gets it</FieldLabel>
          <SegmentedControl
            value={delivery}
            onChange={setDelivery}
            options={DELIVERIES}
            ariaLabel="How the agent gets it"
          />
        </Field>
        {delivery === 'hidden' && (
          <>
            <Field>
              <FieldLabel htmlFor="secret-url">MCP server URL</FieldLabel>
              <Input
                id="secret-url"
                value={url}
                placeholder="https://mcp.example.com/mcp"
                spellCheck={false}
                onChange={(event) => setUrl(event.target.value)}
              />
              <FieldDescription>
                The machine serves it to {agentName} and sends the secret only to this address.
              </FieldDescription>
            </Field>
            <Field>
              <FieldLabel htmlFor="secret-header-name">Header</FieldLabel>
              <Input
                id="secret-header-name"
                value={headerName}
                spellCheck={false}
                onChange={(event) => setHeaderName(event.target.value)}
              />
            </Field>
            <Field>
              <FieldLabel htmlFor="secret-header-template">Header value</FieldLabel>
              <Input
                id="secret-header-template"
                value={headerTemplate}
                spellCheck={false}
                aria-invalid={trimmed !== '' && !templateValid}
                onChange={(event) => setTemplate(event.target.value)}
              />
              {trimmed !== '' && !templateValid && (
                <FieldError>It must hold {`{${trimmed}}`}, where the secret goes.</FieldError>
              )}
            </Field>
          </>
        )}
        {!existing && (
          <Field>
            <FieldLabel htmlFor="secret-expiry">Expires (optional)</FieldLabel>
            <Input
              id="secret-expiry"
              type="datetime-local"
              value={expiry}
              onChange={(event) => setExpiry(event.target.value)}
            />
            <FieldDescription>{EXPIRY_NOTE}</FieldDescription>
          </Field>
        )}
        <Field>
          <FieldLabel htmlFor="secret-session-hours">Longest a session keeps it (hours)</FieldLabel>
          <Input
            id="secret-session-hours"
            type="number"
            min={1}
            max={MAX_SESSION_HOURS}
            value={hours}
            aria-invalid={!hoursValid}
            onChange={(event) => setHours(event.target.value)}
          />
          {!hoursValid && <FieldError>From 1 to {MAX_SESSION_HOURS} hours.</FieldError>}
        </Field>
        {warnings.length > 0 && (
          <Alert variant="warning">
            <TriangleAlert />
            <AlertDescription>
              <ul className="list-disc space-y-0.5 pl-4">
                {warnings.map((warning) => (
                  <li key={warning}>{warning}</li>
                ))}
              </ul>
            </AlertDescription>
          </Alert>
        )}
        {machineName !== null && sealing.note}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        {done && (
          <p role="status" className="text-sm text-foreground-muted">
            {done}
          </p>
        )}
        <div className="flex justify-end">
          <Button type="submit" size="sm" disabled={!canGive}>
            {busy && <Spinner className="size-3.5" />}
            Give secret
          </Button>
        </div>
      </form>
    </section>
  );
}
