import { useMutation, useQueryClient } from '@tanstack/react-query';
import { KeyRound, LogOut, Plus } from 'lucide-react';
import { type ReactNode, useRef, useState } from 'react';
import type { MachineLoginInput } from '../contracts/machine-logins';
import {
  type BoxLoginCandidate,
  type BoxModelLogin,
  boxLoginRemoval,
  boxLoginRemovalDescription,
  boxModelLoginSupport,
} from '../model/box-model-logins';
import { type ModelProvider, modelProviderLabel } from '../model/model-key-login';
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
import { RelativeTime } from '../primitives/relative-time';
import { GiveMachineLogin, type OperationOutcome } from './give-machine-login';
import type { MachineProvidersAccess } from './machine-providers';
import { RemoveProviderLoginDialog } from './remove-provider-login';

/** A box model login as the form gives it: the model-key login, for the model provider it names. */
export type BoxModelLoginInput = Extract<MachineLoginInput, { source: 'model-key' }>;

/**
 * The form giving a Switch Cloud box a model login: a model provider's key
 * (or, for Vertex AI, a service account key), with what that model
 * provider needs, sealed by the app (`give`) under the model provider's
 * box login id and taken up by the box. Giving one for a model provider the
 * box already has a login for replaces it. One the box refuses is taken back
 * (`withdraw`), as a provider's own login is.
 */
export function GiveBoxModelLogin({
  machineName,
  modelProviders,
  note,
  queryKey,
  give,
  outcome,
  withdraw,
  failureText,
  sealing,
  onClose,
}: {
  machineName: string;
  /** The model providers the box takes a login for (`boxModelProviders`). */
  modelProviders: readonly ModelProvider[];
  /** Said after the hint, for the providers on the box (`boxModelLoginNote`). */
  note: string | null;
  queryKey: readonly unknown[];
  /** Seals and sends the login for its model provider; answers the operation the box takes it up with. */
  give: (login: BoxModelLoginInput) => Promise<string>;
  outcome: (operationId: string) => Promise<OperationOutcome>;
  /** Takes back the box's login for `provider`: one the box refused is never kept. */
  withdraw: (provider: ModelProvider) => Promise<void>;
  failureText: (error: unknown, fallback: string) => string;
  sealing: { note: ReactNode; ready: boolean } | null;
  onClose: () => void;
}) {
  // The model provider of the login last given, which a refusal takes back.
  const given = useRef<ModelProvider | null>(null);
  // None while the providers it runs are still read: there is nothing to give it a login for yet.
  if (modelProviders.length === 0)
    return (
      <p className="text-[13px] text-[var(--fg-dim)]">
        No provider on {machineName} takes a model login.
      </p>
    );
  return (
    <GiveMachineLogin
      machineName={machineName}
      provider="model-login"
      providerName="Model login"
      account=""
      kinds={[{ value: 'model-key', label: 'Model provider key' }]}
      modelKey={boxModelLoginSupport(modelProviders)}
      thisComputer={false}
      browser={null}
      browserNote={null}
      queryKey={queryKey}
      give={(login) => {
        if (login.source !== 'model-key') throw new Error('A model login is a model provider key.');
        given.current = login.provider;
        return give(login);
      }}
      outcome={outcome}
      withdraw={() => (given.current ? withdraw(given.current) : Promise.resolve())}
      failureText={failureText}
      sealing={sealing}
      onClose={onClose}
      title="Add a model login"
      hint={`Give ${machineName} a model provider’s key once. Every provider there that can use that model provider signs in with it, unless it has a login of its own. One for a model provider ${machineName} already has a login for replaces it.${note ? ` ${note}` : ''}`}
      succeededText={`${machineName} has the login. Providers there without a login of their own use it.`}
    />
  );
}

/**
 * The Model logins section of a Switch Cloud box's AI providers: the box's
 * model logins, each with when it was last given, a form to add one, and
 * Remove, which asks first, naming the providers it signs out. A login is
 * added only where the box takes one for some model provider, keeps a key to
 * seal it to, and can be reached (`access`): Switch Cloud its owner stopped
 * is started first, after asking, before the form sends the login.
 */
export function BoxModelLoginsSection({
  machineName,
  logins,
  error,
  candidates,
  modelProviders,
  access,
  acceptsLogins,
  queryKey,
  addForm,
  remove,
  failureText,
}: {
  machineName: string;
  /** Undefined while they load. */
  logins: readonly BoxModelLogin[] | undefined;
  error: unknown;
  /** The providers on the box that could use a model login, to say what removing one signs out. */
  candidates: readonly BoxLoginCandidate[];
  /** The model providers the box takes a login for (`boxModelProviders`); none while they are read. */
  modelProviders: readonly ModelProvider[];
  /** Whether the box can be reached now, and how to start Switch Cloud its owner stopped. */
  access: MachineProvidersAccess;
  /** Whether the box keeps a key a login can be sealed to. */
  acceptsLogins: boolean;
  /** The app's machine queries, read again once a login is removed. */
  queryKey: readonly unknown[];
  /**
   * The add form (`GiveBoxModelLogin`), closed by `onClose`. `ready` is awaited
   * before the form sends anything to the box: it asks to start Switch Cloud
   * its owner stopped, and fails, saying so, when they decline.
   */
  addForm: (onClose: () => void, ready: () => Promise<void>) => ReactNode;
  remove: (provider: ModelProvider) => Promise<void>;
  failureText: (error: unknown, fallback: string) => string;
}) {
  const queryClient = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState<ModelProvider | null>(null);
  // Switch Cloud must be started before the login is sent, or can't be.
  const [held, setHeld] = useState(false);
  // The form's send, waiting on the person to start Switch Cloud.
  const waitingLogin = useRef<{ resolve: () => void; reject: (error: Error) => void } | null>(null);
  const accessNow = useRef(access);
  accessNow.current = access;
  const list = logins ?? [];
  const canAdd = modelProviders.length > 0 && acceptsLogins && access.kind !== 'offline';
  const ready = (): Promise<void> => {
    if (accessNow.current.kind !== 'start') return Promise.resolve();
    return new Promise((resolve, reject) => {
      waitingLogin.current = { resolve, reject };
      setHeld(true);
    });
  };
  const start = useMutation({
    mutationFn: async () => {
      if (access.kind === 'start') await access.start();
    },
    onSuccess: () => {
      setHeld(false);
      waitingLogin.current?.resolve();
      waitingLogin.current = null;
    },
  });
  const decline = () => {
    waitingLogin.current?.reject(new Error(`${machineName} was not started, so nothing was sent.`));
    waitingLogin.current = null;
    setHeld(false);
    start.reset();
  };
  const closeForm = () => {
    decline();
    setAdding(false);
    void queryClient.invalidateQueries({ queryKey });
  };
  return (
    <section aria-label="Model logins" className="mt-4 space-y-2">
      <div className="flex items-baseline justify-between gap-2">
        <div>
          <h3 className="text-[13px] font-medium text-foreground">Model logins</h3>
          <p className="text-[12px] text-[var(--fg-dim)]">
            A model provider login given once to {machineName}, for every provider there that can
            use it and has no login of its own.
          </p>
        </div>
        {!adding && canAdd && (
          <Button
            size="sm"
            variant="ghost"
            onClick={() => (access.kind === 'blocked' ? setHeld(true) : setAdding(true))}
          >
            <Plus className="size-3.5" />
            Add a model login
          </Button>
        )}
      </div>
      {error !== null && error !== undefined && (
        <p role="alert" className="text-xs text-foreground-error">
          {failureText(error, `Could not list ${machineName}’s model logins.`)}
        </p>
      )}
      {logins !== undefined && list.length === 0 && !adding && (
        <p className="text-[13px] text-[var(--fg-dim)]">No model login yet.</p>
      )}
      {list.length > 0 && (
        <ul className="divide-y-[0.5px] divide-[var(--hair-soft)] text-[13px]">
          {list.map((login) => {
            const label = modelProviderLabel(login.modelProvider);
            return (
              <li key={login.modelProvider} className="flex items-center gap-2 py-1.5">
                <KeyRound className="size-3.5 text-[var(--fg-dim)]" />
                <span className="flex-1 truncate text-foreground">{label}</span>
                <span className="text-[12px] text-[var(--fg-dim)]">
                  Revision {login.revision}
                  {login.updatedAt && (
                    <>
                      {' · updated '}
                      <RelativeTime value={login.updatedAt} />
                    </>
                  )}
                </span>
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => setRemoving(login.modelProvider)}
                  aria-label={`Remove the ${label} model login from ${machineName}`}
                >
                  <LogOut className="size-3.5" />
                  Remove
                </Button>
              </li>
            );
          })}
        </ul>
      )}
      {adding && access.kind === 'waking' && (
        <p role="status" className="text-xs text-[var(--fg-dim)]">
          {machineName} is waking up. It picks the login up as soon as it is back, usually in about
          half a minute.
        </p>
      )}
      {adding && addForm(closeForm, ready)}
      <RemoveProviderLoginDialog
        open={removing !== null}
        title={removing ? `Remove ${machineName}’s ${modelProviderLabel(removing)} login?` : ''}
        description={
          removing
            ? boxLoginRemovalDescription(
                removing,
                machineName,
                boxLoginRemoval(removing, candidates, list)
              )
            : ''
        }
        remove={async () => {
          await remove(removing!);
          await queryClient.invalidateQueries({ queryKey });
        }}
        onClose={() => setRemoving(null)}
      />
      <Dialog
        open={held && (access.kind === 'start' || access.kind === 'blocked')}
        onOpenChange={(open) => {
          if (!open && !start.isPending) decline();
        }}
      >
        <DialogContent>
          {access.kind === 'blocked' ? (
            <>
              <DialogHeader>
                <DialogTitle>{machineName} can't be reached</DialogTitle>
              </DialogHeader>
              <DialogContentArea>
                <DialogDescription>
                  Switch can't give {machineName} a model login: {access.reason}
                </DialogDescription>
              </DialogContentArea>
              <DialogFooter>
                <DialogClose render={<Button size="sm" />}>OK</DialogClose>
              </DialogFooter>
            </>
          ) : (
            <>
              <DialogHeader>
                <DialogTitle>Start {machineName}?</DialogTitle>
              </DialogHeader>
              <DialogContentArea>
                <DialogDescription>
                  {machineName} is stopped. Start it to give it the login: it picks it up once it is
                  running, which can take a few minutes.
                </DialogDescription>
                {start.error && (
                  <p role="alert" className="text-sm text-foreground-error">
                    {failureText(start.error, `Could not start ${machineName}.`)}
                  </p>
                )}
              </DialogContentArea>
              <DialogFooter>
                <DialogClose
                  render={<Button variant="outline" size="sm" disabled={start.isPending} />}
                >
                  Cancel
                </DialogClose>
                <Button size="sm" disabled={start.isPending} onClick={() => start.mutate()}>
                  {start.isPending ? 'Starting…' : 'Start and add'}
                </Button>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>
    </section>
  );
}
