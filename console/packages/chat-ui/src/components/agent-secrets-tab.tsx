import { useQuery } from '@tanstack/react-query';
import { format } from 'date-fns';
import { KeyRound, MoreHorizontal, Plus, TriangleAlert } from 'lucide-react';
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
import { Badge } from '../primitives/badge';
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
import { DisclosureRow } from '../primitives/disclosure-row';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '../primitives/dropdown-menu';
import { Field, FieldDescription, FieldError, FieldLabel } from '../primitives/field';
import { Input } from '../primitives/input';
import { RelativeTime } from '../primitives/relative-time';
import { Spinner } from '../primitives/spinner';
import { Textarea } from '../primitives/textarea';
import type { AgentConnectionsRead } from './agent-connections-tab';
import { InlineEditableText } from './inline-editable-text';
import { ServerPage, ServerTableEmpty } from './server-page';

const DELIVERY_LABEL: Record<SecretDelivery, string> = {
  env: 'Variable',
  file: 'File',
};
const DEFAULT_SESSION_HOURS = 24;
export const UNTOLD =
  'Your answer was saved, but the agent could not be told; it will see it in list_my_secrets.';
const MAX_SESSION_HOURS = 30 * 24;

/** How a value is best delivered: a file for one that is several lines, PEM or JSON. */
export function inferDelivery(value: string): SecretDelivery {
  const text = value.trim();
  if (text.includes('\n') || text.startsWith('-----BEGIN ')) return 'file';
  if (!text.startsWith('{') && !text.startsWith('[')) return 'env';
  try {
    JSON.parse(text);
    return 'file';
  } catch {
    return 'env';
  }
}

function deliveryNote(delivery: SecretDelivery, name: string): string {
  if (delivery === 'env') return `The agent gets it as the variable ${name}.`;
  return `The agent gets it as a file named ${name} in its secrets folder.`;
}

/**
 * The warnings the owner reads before giving a secret: who else could reach
 * it through the agent, the machine or the model, and how long it lasts.
 */
export function secretWarnings(input: {
  agentName: string;
  addressingOpen: boolean;
  cloud: boolean;
  expires: boolean;
}): string[] {
  return [
    `${input.agentName}'s model can read this value and can leak it.`,
    input.addressingOpen
      ? `Other people who can address ${input.agentName} can ask it to use this secret.`
      : null,
    input.cloud ? 'The operator of this cloud machine can read its secrets.' : null,
    input.expires
      ? null
      : 'It never expires. Only rotation at its vendor stops it. Use short-lived keys.',
  ].filter((warning) => warning !== null);
}

const EXPIRY_NOTE = 'Expiry stops delivery. It does not revoke the key at its vendor.';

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

/** What the add dialog starts from: a request to answer, or a secret the owner has. */
type Prefill = { name: string; note: string };

function SectionLabel({ children }: { children: ReactNode }) {
  return (
    <h3 className="text-xs font-medium tracking-wide text-foreground-muted uppercase">
      {children}
    </h3>
  );
}

function ExpiryBadge({ expiresAt }: { expiresAt: string | null }) {
  if (!expiresAt) return null;
  const at = new Date(expiresAt);
  const title = format(at, 'd MMM yyyy, HH:mm');
  if (at <= new Date())
    return (
      <Badge variant="destructive" title={title}>
        Expired
      </Badge>
    );
  const sameYear = at.getFullYear() === new Date().getFullYear();
  return (
    <Badge variant="outline" title={title}>
      Expires {format(at, sameYear ? 'd MMM' : 'd MMM yyyy')}
    </Badge>
  );
}

/**
 * An agent's Secrets section, for its owner: what the agent asked for, the
 * secrets given to it, a dialog to give one, and when its sessions were
 * delivered them. The app reads and changes them; a change resolves once
 * what is shown is read again. Sealing is the app's: `sealing.ready` says it
 * has a key it may seal to, and `sealing.note` shows which.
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
  const [adding, setAdding] = useState<{ key: number; prefill: Prefill | null; open: boolean }>({
    key: 0,
    prefill: null,
    open: false,
  });
  const [logOpen, setLogOpen] = useState(false);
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
  const canAdd = machineName !== null && sealing.ready;
  const openAdd = (prefill: Prefill | null) =>
    setAdding((now) => ({ key: now.key + 1, prefill, open: true }));
  const addButton = (
    <Button size="sm" disabled={!canAdd} onClick={() => openAdd(null)}>
      <Plus className="size-4" />
      Add secret
    </Button>
  );

  const page = (children: ReactNode, action?: ReactNode) => (
    <ServerPage
      width={900}
      title="Secrets"
      description={`Keys ${agentName} can use. Sealed on this computer; Switch keeps only ciphertext.`}
      action={action}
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

  const menu = (secret: AgentSecret, granted: boolean) => (
    <DropdownMenu>
      <DropdownMenuTrigger
        render={
          <Button
            variant="ghost"
            size="sm"
            className="size-7 p-0"
            aria-label={`${secret.name} actions`}
          >
            <MoreHorizontal className="size-4" />
          </Button>
        }
      />
      <DropdownMenuContent align="end">
        {!granted && (
          <DropdownMenuItem
            disabled={!canAdd}
            onClick={() => openAdd({ name: secret.name, note: '' })}
          >
            Give to {agentName}…
          </DropdownMenuItem>
        )}
        <DropdownMenuItem
          onClick={() =>
            ask({
              title: `Change when ${secret.name} expires?`,
              description: `The expiry is sealed with the value. A change revokes ${secret.name} from every agent that holds it, and you must give it to each again. ${EXPIRY_NOTE}`,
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
          Edit expiry…
        </DropdownMenuItem>
        <DropdownMenuSeparator />
        {granted && (
          <DropdownMenuItem
            variant="destructive"
            onClick={() =>
              ask({
                title: `Revoke ${secret.name}?`,
                description: `${agentName}'s next sessions do not get it. Running sessions that have it stop within about 30 seconds. Copies that it made can remain: rotate the key if that matters.`,
                action: 'Revoke',
                run: () => revoke(secret.id),
              })
            }
          >
            Revoke
          </DropdownMenuItem>
        )}
        <DropdownMenuItem
          variant="destructive"
          onClick={() =>
            ask({
              title: `Delete ${secret.name}?`,
              description: `Switch revokes it from every agent that has it, not only ${agentName}, and deletes it.`,
              action: 'Delete',
              run: () => deleteSecret(secret.id),
            })
          }
        >
          Delete
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
  const row = (secret: AgentSecret, grant: AgentSecretGrant | null) => (
    <li key={grant?.grant_id ?? secret.id} className="flex items-center gap-3 px-3 py-2 text-sm">
      <div className="min-w-0 flex-1 space-y-0.5">
        <code className="block font-mono">{secret.name}</code>
        <NoteText
          note={secret.note}
          onCommit={(note) => act(() => setNote(secret.id, note), 'Could not change the note.')}
        />
      </div>
      <div className="flex shrink-0 items-center gap-1.5">
        {grant && <Badge variant="secondary">{DELIVERY_LABEL[grant.delivery]}</Badge>}
        <ExpiryBadge expiresAt={secret.expires_at} />
      </div>
      {menu(secret, grant !== null)}
    </li>
  );

  return page(
    <>
      {untold && (
        <Alert variant="warning">
          <TriangleAlert />
          <AlertDescription>{UNTOLD}</AlertDescription>
        </Alert>
      )}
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
      {machineName === null ? (
        <Alert variant="warning">
          <TriangleAlert />
          <AlertDescription>
            {agentName} runs on no machine, so there is no key to seal a secret to. Put it on a
            machine first.
          </AlertDescription>
        </Alert>
      ) : (
        !sealing.ready && sealing.note
      )}
      {requests.isError && (
        <p role="alert" className="text-sm text-destructive">
          {failureText(requests.error, 'Could not load what your agents asked for.')}
        </p>
      )}

      {asked.length > 0 && (
        <section className="space-y-2">
          <SectionLabel>Requests from {agentName}</SectionLabel>
          {asked.map((request) => (
            <div
              key={request.request_id}
              className="flex items-start gap-3 rounded-lg border border-border bg-background-1 p-3 text-sm"
            >
              <KeyRound className="mt-0.5 size-4 shrink-0 text-foreground-muted" />
              <div className="min-w-0 flex-1 space-y-0.5">
                <code className="font-mono">{request.name}</code>
                <p className="[overflow-wrap:anywhere]">{request.purpose}</p>
                <p className="text-xs text-foreground-muted">
                  Asked <RelativeTime value={request.requested_at} />
                </p>
              </div>
              <Button
                size="sm"
                disabled={!canAdd}
                onClick={() => openAdd({ name: request.name, note: request.purpose })}
              >
                Give
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={() =>
                  act(
                    async () => answered(await declineRequest(request.request_id)),
                    `Could not decline ${request.name}.`
                  )
                }
              >
                Decline
              </Button>
            </div>
          ))}
        </section>
      )}

      <section className="space-y-2">
        {asked.length > 0 && <SectionLabel>Given to {agentName}</SectionLabel>}
        {given.length === 0 ? (
          <ServerTableEmpty>
            <div className="flex flex-col items-center gap-2">
              <KeyRound className="size-6 text-foreground-muted" />
              <p className="font-medium text-foreground">No secrets yet</p>
              <p>Add a key or password. {agentName} gets it in its next session.</p>
              <div className="mt-2">{addButton}</div>
            </div>
          </ServerTableEmpty>
        ) : (
          <ul className="divide-y divide-border rounded-lg border border-border">
            {given.map(({ secret, grant }) => row(secret, grant))}
          </ul>
        )}
      </section>

      {ungranted.length > 0 && (
        <section className="space-y-2">
          <SectionLabel>Not given to any agent</SectionLabel>
          <ul className="divide-y divide-border rounded-lg border border-border">
            {ungranted.map((secret) => row(secret, null))}
          </ul>
        </section>
      )}

      <div>
        <DisclosureRow
          open={logOpen}
          title="Recent use"
          meta={deliveries.isPending ? undefined : delivered.length}
          onToggle={() => setLogOpen((open) => !open)}
        />
        {logOpen && (
          <div className="pt-2">
            {deliveries.isError ? (
              <p role="alert" className="text-sm text-destructive">
                {failureText(deliveries.error, 'Could not load the delivery log.')}
              </p>
            ) : deliveries.isPending ? (
              <p className="flex items-center gap-2 text-sm">
                <Spinner /> Loading the delivery log…
              </p>
            ) : delivered.length === 0 ? (
              <ServerTableEmpty>No session of {agentName} got a secret yet.</ServerTableEmpty>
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
          </div>
        )}
      </div>

      <GiveSecretDialog
        key={adding.key}
        open={adding.open}
        onClose={() => setAdding((now) => ({ ...now, open: false }))}
        prefill={adding.prefill}
        agentName={agentName}
        canAdd={canAdd}
        cloud={cloud}
        addressingOpen={addressingOpen}
        owned={owned}
        sealingNote={sealing.note}
        checkName={checkName}
        give={async (input) => answered(await give(input))}
        onGiven={(said) => {
          setActionError(null);
          setNotice(said);
        }}
      />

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
    </>,
    given.length > 0 ? addButton : undefined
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
 * Gives the agent a secret. The value lives in this dialog's state only until
 * it is handed to `give`, and is cleared once that settles, either way, and
 * when the dialog closes; it is never kept in a query or mutation cache.
 */
function GiveSecretDialog({
  open,
  onClose,
  prefill,
  agentName,
  canAdd,
  cloud,
  addressingOpen,
  owned,
  sealingNote,
  checkName,
  give,
  onGiven,
}: {
  open: boolean;
  onClose: () => void;
  prefill: Prefill | null;
  agentName: string;
  /** Whether there is a machine key to seal to. */
  canAdd: boolean;
  cloud: boolean;
  addressingOpen: boolean;
  owned: AgentSecret[];
  sealingNote: ReactNode;
  checkName: (name: string) => Promise<string | null>;
  give: (input: GiveAgentSecretInput) => Promise<void>;
  /** Says what was given, once the dialog closed. */
  onGiven: (said: string) => void;
}) {
  const [name, setName] = useState(prefill?.name ?? '');
  const [value, setValue] = useState('');
  const [note, setNoteText] = useState(prefill?.note ?? '');
  const [expiry, setExpiry] = useState('');
  const [hours, setHours] = useState(String(DEFAULT_SESSION_HOURS));
  const [more, setMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const trimmed = name.trim();
  const nameCheck = useQuery({
    queryKey: ['secret-name-problem', trimmed],
    queryFn: () => checkName(trimmed),
    enabled: trimmed !== '',
    staleTime: Infinity,
  });
  const nameProblem = nameCheck.data ? `${trimmed} ${nameCheck.data}.` : null;
  const existing = owned.find((secret) => secret.name === trimmed) ?? null;
  const sessionHours = Number(hours);
  const hoursValid =
    Number.isInteger(sessionHours) && sessionHours >= 1 && sessionHours <= MAX_SESSION_HOURS;
  const delivery = inferDelivery(value);
  const expires = existing ? existing.expires_at !== null : expiry !== '';
  const warnings = secretWarnings({ agentName, addressingOpen, cloud, expires });
  const complete = trimmed !== '' && nameCheck.data === null && value !== '' && hoursValid;
  const canGive = canAdd && complete && !busy;
  const summary = [
    existing ? null : note.trim() || null,
    expires ? 'expires' : 'never expires',
    `${hours} h per session`,
  ]
    .filter((part) => part !== null)
    .join(' · ');

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await give({
        name: trimmed,
        value,
        note: existing ? existing.note : note,
        expiresAt: existing ? existing.expires_at : expiry ? new Date(expiry).toISOString() : null,
        delivery,
        sessionMaxSeconds: sessionHours * 3600,
      });
      onClose();
      onGiven(`${trimmed} was given to ${agentName}. Its next session gets it.`);
    } catch (failure) {
      setError(failureText(failure, `Could not give ${trimmed} to ${agentName}.`));
    } finally {
      setValue('');
      setBusy(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (next || busy) return;
        setValue('');
        onClose();
      }}
    >
      <DialogContent>
        <form
          className="flex min-h-0 flex-col"
          onSubmit={(event) => {
            event.preventDefault();
            if (canGive) void submit();
          }}
        >
          <DialogHeader>
            <DialogTitle>{prefill ? `Give ${prefill.name}` : 'Add secret'}</DialogTitle>
          </DialogHeader>
          <DialogContentArea className="gap-4">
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
                  You already have {existing.name}. It keeps its note and expiry (
                  {existing.expires_at ? (
                    <AbsoluteTime value={existing.expires_at} includeYear />
                  ) : (
                    'never'
                  )}
                  ).
                </FieldDescription>
              ) : null}
            </Field>
            <Field>
              <FieldLabel htmlFor="secret-value">Value</FieldLabel>
              <Textarea
                id="secret-value"
                rows={1}
                value={value}
                autoComplete="off"
                spellCheck={false}
                data-1p-ignore
                data-lpignore="true"
                className="min-h-8 font-mono [-webkit-text-security:disc]"
                onChange={(event) => setValue(event.target.value)}
              />
              <FieldDescription className="text-foreground-muted">
                {deliveryNote(delivery, trimmed || 'NAME')}
              </FieldDescription>
            </Field>
            <Alert variant="warning">
              <TriangleAlert />
              <AlertDescription className="[&_p:not(:last-child)]:mb-1">
                {warnings.map((warning) => (
                  <p key={warning}>{warning}</p>
                ))}
              </AlertDescription>
            </Alert>
            <div>
              <DisclosureRow
                open={more}
                title="More options"
                summary={summary}
                onToggle={() => setMore((now) => !now)}
              />
              {more && (
                <div className="flex flex-col gap-4 pt-3">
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
                  {!existing && (
                    <Field>
                      <FieldLabel htmlFor="secret-expiry">Expires (optional)</FieldLabel>
                      <Input
                        id="secret-expiry"
                        type="datetime-local"
                        value={expiry}
                        onChange={(event) => setExpiry(event.target.value)}
                      />
                      <FieldDescription className="text-foreground-muted">
                        {EXPIRY_NOTE}
                      </FieldDescription>
                    </Field>
                  )}
                  <Field>
                    <FieldLabel htmlFor="secret-session-hours">Longest session (hours)</FieldLabel>
                    <Input
                      id="secret-session-hours"
                      type="number"
                      min={1}
                      max={MAX_SESSION_HOURS}
                      value={hours}
                      aria-invalid={!hoursValid}
                      onChange={(event) => setHours(event.target.value)}
                    />
                    {hoursValid ? (
                      <FieldDescription className="text-foreground-muted">
                        Switch stops a session that runs longer.
                      </FieldDescription>
                    ) : (
                      <FieldError>From 1 to {MAX_SESSION_HOURS} hours.</FieldError>
                    )}
                  </Field>
                </div>
              )}
            </div>
            {sealingNote}
          </DialogContentArea>
          {error && (
            <p role="alert" className="px-6 pb-2 text-xs text-destructive">
              {error}
            </p>
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={busy}
              onClick={() => {
                setValue('');
                onClose();
              }}
            >
              Cancel
            </Button>
            <Button type="submit" size="sm" disabled={!canGive}>
              {busy && <Spinner className="size-3.5" />}
              Give to {agentName}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
