import { Check, Copy, Plus, Trash2 } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import type {
  ApiKeyRow,
  ApiKeySections,
  ApiKeysHost,
  ApiKeysState,
  CreatedApiKey,
} from '../contracts/api-keys';
import {
  DEFAULT_KEY_LIFETIME,
  describeCreatedKeyExpiry,
  formatKeyExpiry,
  KEY_LIFETIMES,
  type KeyLifetimeChoice,
  keyLifetime,
  NEVER_EXPIRES_WARNING,
} from '../model/api-keys';
import { Alert } from '../primitives/alert';
import { Button } from '../primitives/button';
import { Input } from '../primitives/input';
import { SegmentedControl } from '../primitives/segmented-control';
import { Spinner } from '../primitives/spinner';

/**
 * A person's API keys: the keys that add agents, with the form that makes one
 * and the key just made, their agents' own keys, and any retired ones. Each
 * row offers copying and deleting where the key says it may; a list of other
 * people's keys names whose each is.
 */
export function ApiKeys({ state, host }: { state: ApiKeysState; host: ApiKeysHost }) {
  const [created, setCreated] = useState<CreatedApiKey | null>(null);

  if (state.kind === 'loading') {
    return (
      <div className="flex items-center gap-2 text-sm text-foreground-muted">
        <Spinner /> Loading keys…
      </div>
    );
  }
  if (state.kind === 'failed') {
    return <p className="text-sm text-destructive">{state.message}</p>;
  }
  const { registration, agent, retired }: ApiKeySections = state.keys;
  const { words } = host;

  return (
    <div className="space-y-8">
      <section className="space-y-3">
        <SectionLabel>{words.registrationTitle}</SectionLabel>
        {words.registrationNote && (
          <p className="text-sm text-foreground-muted">{words.registrationNote}</p>
        )}
        <CreateKey
          host={host}
          onCreated={(key) => {
            setCreated(key);
            host.changed();
          }}
        />
        {created && <CreatedKey host={host} created={created} onDismiss={() => setCreated(null)} />}
        <KeyTable host={host} keys={registration} empty={words.noRegistrationKeys} />
      </section>
      <section className="space-y-3">
        <SectionLabel>Agent keys</SectionLabel>
        <p className="text-sm text-foreground-muted">{words.agentNote}</p>
        <KeyTable host={host} keys={agent} empty={words.noAgentKeys} />
      </section>
      {retired.length > 0 && (
        <section className="space-y-3">
          <SectionLabel>Retired keys</SectionLabel>
          <p className="text-sm text-foreground-muted">{words.retiredNote}</p>
          <KeyTable host={host} keys={retired} empty="" />
        </section>
      )}
    </div>
  );
}

/** A small uppercase label over a group of rows. */
function SectionLabel({ children }: { children: ReactNode }) {
  return (
    <h2 className="text-xs font-medium tracking-wide text-foreground-muted uppercase">
      {children}
    </h2>
  );
}

function CreateKey({
  host,
  onCreated,
}: {
  host: ApiKeysHost;
  onCreated: (key: CreatedApiKey) => void;
}) {
  const [label, setLabel] = useState('');
  const [lifetime, setLifetime] = useState<KeyLifetimeChoice>(DEFAULT_KEY_LIFETIME);
  const [pending, setPending] = useState(false);
  const create = async () => {
    setPending(true);
    try {
      const key = await host.create(label.trim(), keyLifetime(lifetime));
      setLabel('');
      setLifetime(DEFAULT_KEY_LIFETIME);
      onCreated(key);
    } catch (error) {
      host.failed(error, 'Could not create the key.');
    } finally {
      setPending(false);
    }
  };
  return (
    <form
      className="space-y-2"
      onSubmit={(event) => {
        event.preventDefault();
        if (label.trim()) void create();
      }}
    >
      <div className="flex flex-wrap items-center gap-2">
        <Input
          aria-label="New key's label"
          placeholder={host.words.labelPlaceholder}
          value={label}
          maxLength={255}
          onChange={(event) => setLabel(event.target.value)}
          className="max-w-sm"
        />
        <Button type="submit" size="sm" disabled={!label.trim() || pending}>
          <Plus className="size-4" />
          {host.words.createButton}
        </Button>
      </div>
      <div className="flex items-center gap-2 text-sm text-foreground-muted">
        <span>Expires after</span>
        <SegmentedControl
          value={lifetime}
          onChange={setLifetime}
          options={KEY_LIFETIMES}
          ariaLabel="Expires after"
        />
      </div>
      {lifetime === 'never' && <Alert variant="warning">{NEVER_EXPIRES_WARNING}</Alert>}
    </form>
  );
}

/** A key just made: shown in full here, once, so it can be copied. */
function CreatedKey({
  host,
  created,
  onDismiss,
}: {
  host: ApiKeysHost;
  created: CreatedApiKey;
  onDismiss: () => void;
}) {
  return (
    <div className="space-y-2 rounded-lg border border-border bg-background-1 p-3">
      <p className="text-sm text-foreground">
        <span className="font-medium">{created.label}</span> is ready. Copy it here, or later from
        the list below. {describeCreatedKeyExpiry(created.expiresAt)}
      </p>
      <div className="flex items-center gap-2">
        <code className="min-w-0 flex-1 truncate rounded bg-background-2 px-2 py-1 font-mono text-xs">
          {created.key}
        </code>
        <CopyKeyButton
          label="Copy key"
          read={() => Promise.resolve(created.key)}
          onFailed={(error) => host.failed(error, 'Could not copy the key.')}
        />
        <Button size="sm" variant="ghost" onClick={onDismiss}>
          Done
        </Button>
      </div>
    </div>
  );
}

function KeyTable({ host, keys, empty }: { host: ApiKeysHost; keys: ApiKeyRow[]; empty: string }) {
  if (keys.length === 0) return <p className="text-sm text-foreground-muted">{empty}</p>;
  const now = new Date();
  const owners = keys.some((key) => key.owner !== null);
  const held = keys.some((key) => key.type === 'retired');
  return (
    <div className="overflow-hidden rounded-lg border border-border">
      <table className="w-full border-collapse text-sm">
        <thead>
          <tr className="border-b border-border text-left text-xs text-foreground-muted">
            <th className="px-3 py-2 font-normal">Label</th>
            {owners && <th className="px-3 py-2 font-normal">Owner</th>}
            <th className="px-3 py-2 font-normal">Fingerprint</th>
            <th className="px-3 py-2 font-normal">Created</th>
            <th className="px-3 py-2 font-normal">Expires</th>
            {held && <th className="px-3 py-2 font-normal">Held by</th>}
            <th className="px-3 py-2" />
          </tr>
        </thead>
        <tbody>
          {keys.map((key) => (
            <tr key={key.id} className="border-b border-border last:border-b-0">
              <td className="px-3 py-2 text-foreground">{key.label}</td>
              {owners && <td className="px-3 py-2 text-foreground-muted">{key.owner}</td>}
              <td className="px-3 py-2 font-mono text-xs text-foreground-muted">{key.keyPrefix}</td>
              <td className="px-3 py-2 text-foreground-muted">{key.createdAt.slice(0, 10)}</td>
              <ExpiryCell expiresAt={key.expiresAt} now={now} />
              {held && (
                <td className="px-3 py-2 text-foreground-muted">
                  {key.heldBy === null ? 'No agent' : `${key.heldBy}: delete the agent first`}
                </td>
              )}
              <td className="px-3 py-2">
                <span className="flex items-center justify-end gap-1">
                  {key.canCopy && (
                    <CopyKeyButton
                      label={`Copy ${key.label}`}
                      read={() => host.reveal(key)}
                      onFailed={(error) => host.failed(error, 'Could not copy the key.')}
                    />
                  )}
                  {key.canDelete && <DeleteKeyButton host={host} apiKey={key} />}
                </span>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ExpiryCell({ expiresAt, now }: { expiresAt: string | null; now: Date }) {
  const text = formatKeyExpiry(expiresAt, now);
  const expired = expiresAt !== null && new Date(expiresAt) <= now;
  return (
    <td className={expired ? 'px-3 py-2 text-destructive' : 'px-3 py-2 text-foreground-muted'}>
      {text}
    </td>
  );
}

function CopyKeyButton({
  label,
  read,
  onFailed,
}: {
  label: string;
  read: () => Promise<string>;
  onFailed: (error: unknown) => void;
}) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(await read());
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch (error) {
      onFailed(error);
    }
  };
  return (
    <Button size="icon-sm" variant="ghost" aria-label={label} onClick={() => void copy()}>
      {copied ? <Check className="size-4" /> : <Copy className="size-4" />}
    </Button>
  );
}

/** Deleting a key stops whatever still uses it, so it asks first. */
function DeleteKeyButton({ host, apiKey }: { host: ApiKeysHost; apiKey: ApiKeyRow }) {
  const [confirming, setConfirming] = useState(false);
  const [pending, setPending] = useState(false);
  const remove = async () => {
    setPending(true);
    try {
      await host.remove(apiKey);
      setConfirming(false);
      host.changed();
    } catch (error) {
      setConfirming(false);
      host.failed(error, 'Could not delete the key.');
    } finally {
      setPending(false);
    }
  };
  if (!confirming) {
    return (
      <Button
        size="icon-sm"
        variant="ghost"
        aria-label={`Delete ${apiKey.label}`}
        onClick={() => setConfirming(true)}
      >
        <Trash2 className="size-4" />
      </Button>
    );
  }
  return (
    <span className="flex items-center gap-1">
      <span className="text-xs text-foreground-muted">{host.words.confirmDelete(apiKey)}</span>
      <Button size="sm" variant="ghost" disabled={pending} onClick={() => setConfirming(false)}>
        No
      </Button>
      <Button size="sm" variant="destructive" disabled={pending} onClick={() => void remove()}>
        {pending ? 'Deleting…' : 'Delete'}
      </Button>
    </span>
  );
}
